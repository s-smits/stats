//
//  fleet.swift
//  GPU
//
//  Other machines' GPU from the fleet stream (Kit's Fleet.swift), which the preview
//  draws like this Mac's, keeping fifteen minutes of readings each.
//

import Cocoa
import Kit

/// One machine's GPU readings over the last fifteen minutes.
internal final class FleetHost {
    let label: String
    private(set) var local: Bool = false
    private(set) var state: String = "connecting"
    /// The last GPU reading.
    private(set) var latest: FleetEntry.GPU? = nil
    /// Out of 1.
    let utilization = LineChartData(capacity: Fleet.capacity)
    /// In bytes.
    let memory = LineChartData(capacity: Fleet.capacity)

    init(label: String) {
        self.label = label
    }

    func record(_ entry: FleetEntry) {
        self.local = entry.local
        self.state = entry.state
        guard entry.state == "read", let gpu = entry.gpu else { return }
        self.latest = gpu
        self.utilization.append(DoubleValue(gpu.device / 100))
        if let memory = gpu.memory {
            self.memory.append(DoubleValue(memory))
        }
    }

    /// The model and its cores, as the preview's title shows them, then the state when not read.
    var title: String {
        guard let gpu = self.latest else {
            return "\(self.label) • \(self.state == "read" ? localizedString("No GPU reading") : Fleet.stateText(self.state))"
        }
        var title = gpu.model
        if let cores = gpu.cores {
            title.append(" (\(cores) cores)")
        }
        if self.state != "read" {
            title.append(" • \(Fleet.stateText(self.state))")
        }
        return title
    }
}
