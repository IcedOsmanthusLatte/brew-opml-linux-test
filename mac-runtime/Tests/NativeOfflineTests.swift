import AppKit
import Foundation
import ImageIO
import Vision
import XCTest

struct OfflineSample: Decodable {
    let id: String
    let feed_title: String
    let article_title: String
    let body: String
    let excerpt: String?
    let marker: [Int]
}

struct OfflinePlan: Decodable {
    let app: String
    let mode: String
    let bundle_path: String
    let fixture_path: String
    let proof_dir: String
    let origin: String
    let samples: [OfflineSample]

    static func read() throws -> Self {
        let config = URL(fileURLWithPath: "/tmp/brew-mac-offline/config.json")
        return try JSONDecoder().decode(Self.self, from: Data(contentsOf: config))
    }

    func proofURL(_ name: String) -> URL {
        URL(fileURLWithPath: proof_dir, isDirectory: true).appendingPathComponent(name)
    }
}

struct CurlResult: Codable {
    let exit_code: Int32
    let http_code: String
    let details: String

    var noConnection: Bool {
        http_code == "000" && (exit_code == 7 || exit_code == 28)
    }
}

struct ReadingObservation: Encodable {
    let stage: String
    let sample: String
    let method: String
    let selected_feed: Bool
    let selected_article: Bool
    let full_body_visible: Bool
    let full_body_in_detail_accessibility_tree: Bool
    let excerpt_visible: Bool
    let excerpt_in_detail_accessibility_tree: Bool
    let image_marker_visible: Bool
    let image_marker_pixels: Int
    let detail_pane_identified: Bool
    let image_marker_threshold: Int
    let evidence: [String]
    let visible_text: [String]
}

struct RunEvidence: Encodable {
    var network: [String: CurlResult] = [:]
    var feed_download_verified = false
    var before_cutoff_log: String?
    var listener_stop_logged = false
    var restart_confirmed = false
    var observations: [ReadingObservation] = []
}

final class NativeOfflineTests: XCTestCase {
    @MainActor
    func testNativeOfflineReading() throws {
        continueAfterFailure = false
        let plan = try OfflinePlan.read()
        var proof = RunEvidence()
        defer {
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
            if let data = try? encoder.encode(proof) {
                try? data.write(to: plan.proofURL("reading-observations.json"), options: .atomic)
                attachText(String(decoding: data, as: UTF8.self), name: "reading-observations")
            }
        }

        let health = try curl(plan, path: "/health")
        proof.network["before_cutoff_health"] = health
        XCTAssertEqual(health.exit_code, 0, "Fixture not reachable before launch")
        XCTAssertEqual(health.http_code, "200")
        let app = XCUIApplication(url: URL(fileURLWithPath: plan.bundle_path))
        app.launch()
        defer { attachText(String(app.debugDescription.prefix(42_000)), name: "final-tree") }
        XCTAssertTrue(app.windows.firstMatch.waitForExistence(timeout: 25))
        app.activate()
        dismissFirstRunIfPresent(in: app)
        try saveWindow(of: app, name: "initial-native-window", plan: plan)
        try removeDefaultFeeds(from: app, kind: plan.app)
        expandSidebar(in: app)
        try nativeMenu(app, section: "File", prefixOptions: ["Import Subscriptions", "Import OPML"])
        try chooseInput(in: app, path: plan.fixture_path)
        finishImportIfPresent(in: app)
        expandSidebar(in: app)
        if plan.app == "vienna" {
            try saveWindow(of: app, name: "vienna-after-import-before-refresh", plan: plan)
            // Vienna selects the last imported folder. A neutral pane prevents the
            // refresh from displaying a fixture article before the cutoff.
            let neutral = try locateRow(in: app, title: "Trash", sidebar: true, appName: plan.app)
            neutral?.click()
            let refreshed = clickMenu(in: app, menu: "File", labels: ["Refresh All Subscriptions"],
                                      evidenceName: "vienna-refresh-all")
            XCTAssertTrue(refreshed, "Vienna's native refresh command was unavailable")
        } else {
            for sample in plan.samples {
                let feedFound = try locateRow(in: app, title: sample.feed_title, sidebar: true)
                XCTAssertNotNil(feedFound, "Fixture subscription absent: \(sample.feed_title)")
            }
        }
        let fixtureLog = plan.proofURL("fixture-requests.jsonl")
        proof.feed_download_verified = waitForFeedDownloads(plan.samples, in: fixtureLog, timeout: 15)
        if !proof.feed_download_verified {
            // A neutral refresh guarantees we exercise the ordinary refresh path without opening items.
            let labels = ["Refresh All", "Refresh Subscriptions", "Refresh Feeds", "Refresh"]
            let menus = plan.app == "vienna" ? ["Folder", "File"] : ["File", "Feed"]
            let refreshed = menus.contains {
                clickMenu(in: app, menu: $0, labels: labels, evidenceName: "manual-refresh-" + $0)
            }
            if !refreshed { app.typeKey("r", modifierFlags: [.command, .shift]) }
            proof.feed_download_verified = waitForFeedDownloads(plan.samples, in: fixtureLog, timeout: 15)
        }
        XCTAssertTrue(proof.feed_download_verified, "Both feeds must have returned 200 to the native app before cutoff")
        try saveWindow(of: app, name: "after-import-no-article-clicks", plan: plan)

        if plan.mode == "preread" {
            for sample in plan.samples {
                proof.observations.append(contentsOf: try captureReading(sample, stage: "online", in: app, plan: plan))
            }
        }

        let beforeCutoff = (try? Data(contentsOf: fixtureLog)) ?? Data()
        let preLog = "before-cutoff-requests.jsonl"
        try? beforeCutoff.write(to: plan.proofURL(preLog))
        attachText(String(decoding: beforeCutoff, as: UTF8.self), name: "before-cutoff-requests")
        proof.before_cutoff_log = preLog
        let receipt = try curl(plan, path: "/cutoff", method: "POST")
        proof.network["cutoff_receipt"] = receipt
        XCTAssertEqual(receipt.exit_code, 0, "Fixture shutdown request did not succeed")
        XCTAssertEqual(receipt.http_code, "200")
        proof.listener_stop_logged = waitForListenerStop(in: fixtureLog)
        XCTAssertTrue(proof.listener_stop_logged, "Fixture did not record an actual listener stop")

        for pass in 1...2 {
            for path in ["/health", "/full.xml", "/excerpt.xml", "/article/full", "/article/excerpt",
                         "/image/full.png", "/image/excerpt.png"] {
                let result = try confirmUnreachable(plan, path: path)
                proof.network["offline_\(pass)_\(path)"] = result
                XCTAssertTrue(result.noConnection, "Fixture connection did not fail: \(path)")
            }
        }

        app.terminate()
        XCTAssertTrue(app.wait(for: .notRunning, timeout: 12), "Reader did not quit")
        app.launch()
        XCTAssertTrue(app.windows.firstMatch.waitForExistence(timeout: 20), "Reader did not reopen")
        app.activate()
        dismissFirstRunIfPresent(in: app)
        expandSidebar(in: app)
        proof.restart_confirmed = true
        try saveWindow(of: app, name: "reopened-after-cutoff", plan: plan)
        if plan.app == "vienna", plan.mode == "preread",
           let excerpt = plan.samples.first(where: { $0.id == "excerpt" }) {
            proof.observations.append(try captureRestoredViennaView(excerpt, in: app, plan: plan))
        }
        for sample in plan.samples {
            proof.observations.append(contentsOf: try captureReading(sample, stage: "offline", in: app, plan: plan))
        }
        let finalHealth = try confirmUnreachable(plan, path: "/health")
        proof.network["end_health"] = finalHealth
        XCTAssertTrue(finalHealth.noConnection)
    }

    private func curl(_ plan: OfflinePlan, path: String, method: String = "GET") throws -> CurlResult {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/curl")
        task.arguments = ["--noproxy", "*", "--silent", "--show-error", "--fail", "--max-time", "2",
                          "--request", method, "--header", "Cache-Control: no-cache",
                          "--output", method == "POST" ? "-" : "/dev/null",
                          "--write-out", "\nHTTP=%{http_code}", plan.origin + path]
        let pipe = Pipe()
        task.standardOutput = pipe
        task.standardError = pipe
        try task.run()
        task.waitUntilExit()
        let details = String(decoding: pipe.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        let httpStatus = details.components(separatedBy: "HTTP=").last ?? ""
        return CurlResult(exit_code: task.terminationStatus, http_code: httpStatus, details: details)
    }

    private func confirmUnreachable(_ plan: OfflinePlan, path: String) throws -> CurlResult {
        var result = try curl(plan, path: path)
        for _ in 0..<8 where !result.noConnection {
            Thread.sleep(forTimeInterval: 0.25)
            result = try curl(plan, path: path)
        }
        return result
    }

    private func waitForListenerStop(in log: URL) -> Bool {
        let deadline = Date().addingTimeInterval(5)
        repeat {
            let lines = ((try? String(contentsOf: log, encoding: .utf8)) ?? "").split(separator: "\n")
            for line in lines.reversed() {
                guard let event = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
                      event["event"] as? String == "listener-stopped" else { continue }
                return event["cutoff_requested"] as? Bool == true
            }
            Thread.sleep(forTimeInterval: 0.25)
        } while Date() < deadline
        return false
    }

    private func waitForFeedDownloads(_ samples: [OfflineSample], in log: URL, timeout: TimeInterval) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        let expected = Set(samples.map { "/\($0.id).xml" })
        repeat {
            let lines = ((try? String(contentsOf: log, encoding: .utf8)) ?? "").split(separator: "\n")
            let downloaded = Set(lines.compactMap { line -> String? in
                guard let event = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
                      event["method"] as? String == "GET", event["status"] as? Int == 200 else { return nil }
                return event["path"] as? String
            })
            if downloaded.isSuperset(of: expected) { return true }
            Thread.sleep(forTimeInterval: 0.5)
        } while Date() < deadline
        return false
    }
}
