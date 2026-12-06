//
//  Fleet.swift
//  Kit
//
//  Other machines' CPU and GPU: a command (CPU_fleetLoadCommand) prints one JSON line a reading
//  for every machine it watches. One process serves every module that shows them; each module
//  subscribes through its own FleetStreamReader while it and its switch are on.
//

import Cocoa

/// One line of the command's output: every machine, at one moment.
public struct FleetLine: Codable {
    public let hosts: [FleetEntry]
}

/// One machine in a line: its reading when `state` is `read`, else only its state.
public struct FleetEntry: Codable {
    public struct Split: Codable {
        public let user: Double
        public let system: Double
        public let idle: Double
    }
    public struct Clusters: Codable {
        public let efficiency: Int
        public let performance: Int
    }
    public struct Busiest: Codable, Process_p {
        public let pid: Int
        public let cpu: Double
        public let name: String
        public var icon: NSImage { Constants.defaultProcessIcon }
    }
    /// The first GPU that reports its utilisation; Linux knows only the device's busy share.
    public struct GPU: Codable {
        public let model: String
        public var cores: Int? = nil
        /// Percent busy, as the renderer and tiler below.
        public let device: Double
        public var renderer: Double? = nil
        public var tiler: Double? = nil
        /// The memory in use, in bytes.
        public var memory: Double? = nil
    }

    public let label: String
    public let local: Bool
    /// `read`, `connecting` or `unreachable`.
    public let state: String
    public var cores: Int? = nil
    public var model: String? = nil
    public var clusters: Clusters? = nil
    /// The one-, five- and fifteen-minute load averages.
    public var loads: [Double]? = nil
    /// The whole CPU over the last interval, in percent.
    public var cpu: Split? = nil
    /// Each core's busy share over the last interval, in percent; efficiency cores first.
    public var perCore: [Double]? = nil
    public var top: [Busiest]? = nil
    public var gpu: GPU? = nil
}

public enum Fleet {
    public static let commandKey = "CPU_fleetLoadCommand"
    /// Fifteen minutes of one-second readings.
    public static let capacity = 900

    /// The shell command printing the lines, set with `defaults write eu.exelban.Stats CPU_fleetLoadCommand '<command>'`.
    public static var command: String {
        Store.shared.string(key: commandKey, defaultValue: "")
    }
    public static var available: Bool {
        !command.isEmpty
    }

    public static func enabledKey(_ module: ModuleType) -> String {
        "\(module.stringValue)_fleetLoad"
    }
    public static func enabled(_ module: ModuleType) -> Bool {
        Store.shared.bool(key: enabledKey(module), defaultValue: true)
    }

    /// The machine a module's page shows, by label; empty for this Mac.
    public static func selected(_ module: ModuleType) -> String {
        Store.shared.string(key: "\(module.stringValue)_fleetSelected", defaultValue: "")
    }
    static func select(_ module: ModuleType, _ label: String) {
        Store.shared.set(key: "\(module.stringValue)_fleetSelected", value: label)
    }

    public static func stateText(_ state: String) -> String {
        localizedString(state == "unreachable" ? "Unreachable" : "Connecting…")
    }
}

/// Runs the command in a login shell while anyone subscribes, restarting it when it ends; each
/// subscriber hears every line, and nil when the command stops so its views clear.
final class FleetStream {
    static let shared = FleetStream()

    private let queue = DispatchQueue(label: "eu.exelban.Stats.fleet")
    private var subscribers: [String: (FleetLine?) -> Void] = [:]
    private var task: Process? = nil
    private var output: FileHandle? = nil
    private var buffer = Data()
    private var delay: TimeInterval = 2

    func subscribe(_ key: String, _ handler: @escaping (FleetLine?) -> Void) {
        self.queue.async {
            self.subscribers[key] = handler
            self.launch()
        }
    }

    func unsubscribe(_ key: String) {
        self.queue.sync {
            self.subscribers[key]?(nil)
            self.subscribers[key] = nil
            if self.subscribers.isEmpty { self.end(clear: true) }
        }
    }

    private func launch() {
        guard !self.subscribers.isEmpty, self.task == nil, Fleet.available else { return }

        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/bin/zsh")
        task.arguments = ["-lc", Fleet.command]
        task.standardInput = FileHandle.nullDevice
        task.standardError = FileHandle.nullDevice
        let pipe = Pipe()
        task.standardOutput = pipe
        let output = pipe.fileHandleForReading
        output.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty { handle.readabilityHandler = nil }
            self?.queue.async { self?.received(data) }
        }
        task.terminationHandler = { [weak self] ended in
            self?.queue.async {
                guard let self, self.task === ended else { return }
                self.end(clear: false)
                self.queue.asyncAfter(deadline: .now() + self.delay) { self.launch() }
                self.delay = min(self.delay * 2, 60)
            }
        }

        do {
            try task.run()
            self.task = task
            self.output = output
        } catch let err {
            output.readabilityHandler = nil
            error("error run fleet command: \(err.localizedDescription)")
        }
    }

    /// Ends the command, closing its output so a child it left behind fails its next write and ends
    /// too; `clear` empties the views, which a restart keeps.
    private func end(clear: Bool) {
        self.output?.readabilityHandler = nil
        try? self.output?.close()
        self.output = nil
        if let task = self.task, task.isRunning { task.terminate() }
        self.task = nil
        self.buffer = Data()
        if clear { self.subscribers.values.forEach { $0(nil) } }
    }

    private func received(_ data: Data) {
        guard self.task != nil else { return }
        self.buffer.append(data)
        while let end = self.buffer.firstIndex(of: 0x0A) {
            let line = self.buffer[self.buffer.startIndex..<end]
            self.buffer = Data(self.buffer[self.buffer.index(after: end)...])
            guard let value = try? JSONDecoder().decode(FleetLine.self, from: line) else { continue }
            self.delay = 2
            self.subscribers.values.forEach { $0(value) }
        }
    }
}

/// A module's share of the fleet stream: subscribed while the module and its switch are on.
public class FleetStreamReader: Reader<FleetLine> {
    private let owner: ModuleType

    public override init(_ module: ModuleType, popup: Bool = false, preview: Bool = false, history: Bool = false, callback: @escaping (FleetLine?) -> Void = {_ in }) {
        self.owner = module
        super.init(module, popup: popup, preview: preview, history: history, callback: callback)
    }

    public override func start() {
        guard Fleet.enabled(self.owner) && Fleet.available else {
            self.stop()
            return
        }
        FleetStream.shared.subscribe(self.owner.stringValue) { [weak self] value in
            self?.callbackHandler(value)
        }
    }

    // Always-on: the module pauses only readers that serve a visible view.
    public override func pause() {}

    public override func stop() {
        FleetStream.shared.unsubscribe(self.owner.stringValue)
    }

    public override func terminate() {
        self.stop()
    }
}

/// This Mac, then every other machine the fleet command reports, above a module's page; hidden
/// while it reports none. A pick stores the machine and calls `picked` once the control's own
/// action has returned, since the page rebuilds and replaces it.
public final class FleetPicker: NSSegmentedControl {
    private let module: ModuleType
    private let picked: () -> Void
    private var remotes: [String] = []

    public init(_ module: ModuleType, picked: @escaping () -> Void) {
        self.module = module
        self.picked = picked
        super.init(frame: .zero)
        self.trackingMode = .selectOne
        self.segmentDistribution = .fillEqually
        self.target = self
        self.action = #selector(self.pick)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    /// Each other machine by label and state.
    public func show(_ remotes: [(label: String, state: String)]) {
        let labels = [localizedString("This Mac")] + remotes.map { $0.label }
        if self.segmentCount != labels.count || labels.indices.contains(where: { self.label(forSegment: $0) != labels[$0] }) {
            self.segmentCount = labels.count
            for (i, label) in labels.enumerated() {
                self.setLabel(label, forSegment: i)
            }
        }
        for (i, host) in remotes.enumerated() {
            self.setToolTip(host.state == "read" ? nil : Fleet.stateText(host.state), forSegment: i + 1)
        }
        self.remotes = remotes.map { $0.label }
        let selected = Fleet.selected(self.module)
        self.selectedSegment = self.remotes.firstIndex(of: selected).map { $0 + 1 } ?? 0
        self.isHidden = remotes.isEmpty
    }

    @objc private func pick() {
        let i = self.selectedSegment
        Fleet.select(self.module, i > 0 && i <= self.remotes.count ? self.remotes[i - 1] : "")
        DispatchQueue.main.async { self.picked() }
    }
}
