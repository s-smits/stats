//
//  fleet.swift
//  CPU
//
//  Other machines' CPU from the fleet stream (Kit's Fleet.swift), which the popup
//  summarises and the preview draws like this Mac's, keeping fifteen minutes of
//  readings each.
//

import Cocoa
import Kit

/// One machine's readings over the last fifteen minutes.
internal final class FleetHost {
    let label: String
    private(set) var local: Bool = false
    private(set) var state: String = "connecting"
    /// The last entry that held a reading.
    private(set) var latest: FleetEntry? = nil
    let usage = LineChartData(capacity: Fleet.capacity)
    private var perCore: [[Double]] = []

    init(label: String) {
        self.label = label
    }

    func record(_ entry: FleetEntry) {
        self.local = entry.local
        self.state = entry.state
        guard entry.state == "read", let cpu = entry.cpu else { return }
        self.latest = entry
        self.usage.append(DoubleValue((100 - cpu.idle) / 100))
        if let cores = entry.perCore {
            self.perCore.append(cores)
            if self.perCore.count > Fleet.capacity { self.perCore.removeFirst() }
        }
    }

    /// The minutes the kept readings span.
    var minutes: Int {
        max(1, Int((Double(self.perCore.count) / 60).rounded()))
    }

    /// Each core's mean busy share over the kept readings, out of 1.
    var coreMeans: [Double] {
        guard let width = self.perCore.last?.count else { return [] }
        let kept = self.perCore.filter { $0.count == width }
        return (0..<width).map { core in kept.reduce(0) { $0 + $1[core] } / Double(kept.count) / 100 }
    }

    /// The model, then the cores by kind, as the preview's title shows them.
    var title: (name: String, cores: String) {
        guard let entry = self.latest else { return (self.label, Fleet.stateText(self.state)) }
        var cores = "\(entry.cores ?? 0) cores"
        if let clusters = entry.clusters {
            cores = "\(clusters.efficiency) efficiency • \(clusters.performance) performance"
        }
        if self.state != "read" {
            cores += " • \(Fleet.stateText(self.state))"
        }
        return (entry.model ?? self.label, cores)
    }

    /// Each core as the preview lays it out: efficiency cores first where the machine has both kinds.
    var coreKinds: [core_s] {
        let count = self.latest?.perCore?.count ?? 0
        let efficiency = self.latest?.clusters?.efficiency
        return (0..<count).map { i in
            let type: coreType = efficiency.map { i < $0 ? .efficiency : .performance } ?? .unknown
            return core_s(id: Int32(i), type: type)
        }
    }
}

internal class FleetLoadView: NSStackView {
    private let rows: NSStackView
    private var labels: [String] = []
    private var fields: [ValueField] = []

    /// Called when the section shows, hides or changes its number of rows.
    public var resized: () -> Void = {}

    public init(width: CGFloat) {
        // Kit's popupRow lays a row out against its container's frame width, so the rows need it up front.
        self.rows = NSStackView(frame: NSRect(x: 0, y: 0, width: width, height: 0))
        super.init(frame: NSRect(x: 0, y: 0, width: width, height: 0))
        self.orientation = .vertical
        self.spacing = 0
        self.isHidden = true

        let separator = separatorView(localizedString("Fleet load"), width: width)
        separator.toolTip = "CPU now, then the 1, 5 and 15 minute load against the cores"
        self.addArrangedSubview(separator)
        separator.widthAnchor.constraint(equalTo: self.widthAnchor).isActive = true

        self.rows.orientation = .vertical
        self.rows.spacing = 0
        self.addArrangedSubview(self.rows)
        self.rows.widthAnchor.constraint(equalTo: self.widthAnchor).isActive = true
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    public func render(_ value: FleetLine?) {
        guard let value, !value.hosts.isEmpty else {
            if !self.isHidden {
                self.isHidden = true
                self.resized()
            }
            return
        }

        let labels = value.hosts.map { $0.label }
        let rebuilt = labels != self.labels
        if rebuilt {
            self.rows.arrangedSubviews.forEach { $0.removeFromSuperview() }
            self.fields = labels.map { label in
                let (_, field, row) = popupRow(self.rows, title: "\(label):", value: "")
                row.widthAnchor.constraint(equalTo: self.rows.widthAnchor).isActive = true
                return field
            }
            self.labels = labels
        }

        for (host, field) in zip(value.hosts, self.fields) {
            host.show(in: field)
        }

        if rebuilt || self.isHidden {
            self.isHidden = false
            self.resized()
        }
    }
}

extension FleetEntry {
    /// CPU busy now, then the 1, 5 and 15 minute load against the cores out of 100, and the queue beyond them.
    var summary: String {
        guard self.state == "read", let loads = self.loads else {
            return Fleet.stateText(self.state)
        }
        let cpu = self.cpu.map { "\(Int((100 - $0.idle).rounded()))%" } ?? "–"
        let shares = loads.map { "\(min(100, self.perCore($0)))" }.joined(separator: " · ")
        let queued = loads.first.flatMap { load in self.cores.map { Int((load - Double($0)).rounded()) } } ?? 0
        return "\(cpu)  \(shares)\(queued > 0 ? "  +\(queued)" : "")"
    }

    var tint: NSColor {
        guard self.state == "read" else { return self.state == "unreachable" ? .systemRed : .secondaryLabelColor }
        guard let load = self.loads?.first else { return .textColor }
        let share = self.perCore(load)
        return share >= 100 ? .systemRed : share >= 75 ? .systemOrange : .textColor
    }

    func show(in field: NSTextField) {
        field.stringValue = self.summary
        field.textColor = self.tint
        field.toolTip = self.cores.map { "\($0) cores, load \((self.loads ?? []).map { String(format: "%.2f", $0) }.joined(separator: " / "))" }
    }

    private func perCore(_ load: Double) -> Int {
        guard let cores = self.cores, cores > 0 else { return 0 }
        return Int((100 * load / Double(cores)).rounded())
    }
}
