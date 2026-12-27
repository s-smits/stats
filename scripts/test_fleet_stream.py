#!/usr/bin/env python3
"""Unit tests for scripts/fleet-stream.py."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import unittest

SCRIPT_PATH = pathlib.Path(__file__).with_name("fleet-stream.py")
SPEC = importlib.util.spec_from_file_location("fleet_stream", SCRIPT_PATH)
assert SPEC and SPEC.loader
fleet_stream = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fleet_stream)


class FleetStreamTests(unittest.TestCase):
    def test_parse_host_specs(self) -> None:
        lines = [
            "",
            "# comment",
            "box-a ssh-a ~/tree -",
            "box-b=ssh-b",
            "box-c",
            "box-a duplicate-ignored",
            "box-d\tssh-d\tENV=1",
            "bad-opt=-oProxyCommand=id",
            "bad-opt2 -oProxyCommand=id",
            "bad-space=ssh target",
            "-oProxyCommand=id",
        ]
        self.assertEqual(
            fleet_stream.parse_host_specs(lines),
            [("box-a", "ssh-a"), ("box-b", "ssh-b"), ("box-c", "box-c"), ("box-d", "ssh-d")],
        )

    def test_command_for_host_uses_double_dash_and_persist_flag(self) -> None:
        streaming = fleet_stream.command_for_host("box-a", 1.0, persist=True)
        self.assertIn("--", streaming)
        self.assertEqual(streaming[streaming.index("--") + 1], "box-a")

        one_shot = fleet_stream.command_for_host("box-a", 1.0, persist=False)
        self.assertIn("ControlPath=none", one_shot)
        self.assertNotIn("ControlPersist=300", one_shot)
        self.assertEqual(one_shot[one_shot.index("--") + 1], "box-a")

    def test_split_blocks_handles_multibyte_and_embedded_dashes(self) -> None:
        part1 = "cores 4\nproc 1 1.0 worker---\nmodel café".encode("utf-8")
        # Split mid-UTF-8 character ("é" is 0xc3 0xa9)
        cut = part1.index(b"\xc3") + 1
        blocks, rest = fleet_stream.split_blocks(part1[:cut])
        self.assertEqual(blocks, [])
        blocks, rest = fleet_stream.split_blocks(rest + part1[cut:] + b"\n---\ncores 4\n")
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0].decode("utf-8"), "cores 4\nproc 1 1.0 worker---\nmodel café")
        self.assertEqual(rest, b"cores 4\n")

    def test_detail_of_macos_block_with_gpu(self) -> None:
        block = "\n".join(
            [
                "cores 8",
                "model Apple M1",
                "clusters 4 4",
                "load 1.55 1.72 1.86",
                "cpu 12.5 7.5 80.0",
                "core 10.0 20.0 30.0 40.0 5.0 15.0 25.0 35.0",
                "gpu 42 38 19 5195087872 7 Apple M1",
                "proc 123 45.2 python3",
                "proc 456 12.0 WindowServer",
            ]
        )
        detail = fleet_stream.detail_of(block)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail["cores"], 8)
        self.assertEqual(detail["model"], "Apple M1")
        self.assertEqual(detail["clusters"], {"efficiency": 4, "performance": 4})
        self.assertEqual(detail["loads"], [1.55, 1.72, 1.86])
        self.assertEqual(detail["cpu"], {"user": 12.5, "system": 7.5, "idle": 80.0})
        self.assertEqual(len(detail["perCore"]), 8)
        self.assertEqual(
            detail["gpu"],
            {
                "model": "Apple M1",
                "cores": 7,
                "device": 42.0,
                "renderer": 38.0,
                "tiler": 19.0,
                "memory": 5195087872.0,
            },
        )
        self.assertEqual(
            detail["top"],
            [
                {"pid": 123, "cpu": 45.2, "name": "python3"},
                {"pid": 456, "cpu": 12.0, "name": "WindowServer"},
            ],
        )

    def test_detail_of_linux_gpu_empty_model_and_carries_previous_top(self) -> None:
        prev = {"top": [{"pid": 99, "cpu": 33.3, "name": "worker"}]}
        block = "\n".join(
            [
                "cores 4",
                "model ",
                "load 0.34 0.25 0.43",
                "cpu 4.0 1.0 95.0",
                "core 5.0 2.0 3.0 10.0",
                "gpu 17 - - - - Intel Corporation HD Graphics 630",
            ]
        )
        detail = fleet_stream.detail_of(block, prev)
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertIsNone(detail["model"])
        self.assertIsNone(detail["clusters"])
        self.assertEqual(
            detail["gpu"],
            {
                "model": "Intel Corporation HD Graphics 630",
                "cores": None,
                "device": 17.0,
                "renderer": None,
                "tiler": None,
                "memory": None,
            },
        )
        self.assertEqual(detail["top"], prev["top"])

    def test_detail_of_rejects_malformed_blocks(self) -> None:
        self.assertIsNone(fleet_stream.detail_of(""))
        self.assertIsNone(fleet_stream.detail_of("cores 0\nload 1 2 3\ncpu 10 10 80"))
        self.assertIsNone(fleet_stream.detail_of("cores 8\nload 1 2\ncpu 10 10 80"))
        self.assertIsNone(fleet_stream.gpu_of("- - - - - GPU"))
        self.assertIsNone(fleet_stream.gpu_of("17 - - - - "))

    def test_local_once_roundtrip_and_dedup_local_label(self) -> None:
        out = subprocess.check_output(
            [sys.executable, str(SCRIPT_PATH), "--once", "--local", "this-host", "this-host=unreachable.invalid"],
            text=True,
            timeout=15,
        )
        payload = json.loads(out.strip())
        self.assertIn("at", payload)
        self.assertEqual(len(payload["hosts"]), 1)
        host = payload["hosts"][0]
        self.assertEqual(host["label"], "this-host")
        self.assertTrue(host["local"])
        self.assertEqual(host["state"], "read")
        self.assertGreater(host["cores"], 0)
        self.assertIsNotNone(host["cpu"])
        if host["gpu"] is not None:
            self.assertIsInstance(host["gpu"]["model"], str)
            self.assertIsInstance(host["gpu"]["device"], (int, float))


if __name__ == "__main__":
    unittest.main()
