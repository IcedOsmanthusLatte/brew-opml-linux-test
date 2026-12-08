import AppKit
import ImageIO
import Vision
import XCTest

private struct ProofFrame {
    let text: [String]
    let markerPixels: Int
    let file: String
}

extension NativeOfflineTests {
    @MainActor
    func captureReading(
        _ sample: OfflineSample, stage: String, in app: XCUIApplication, plan: OfflinePlan
    ) throws -> [ReadingObservation] {
        let feed = try locateRow(in: app, title: sample.feed_title, sidebar: true)
        feed?.click()
        let article = try (feed == nil ? nil : locateRow(in: app, title: sample.article_title, sidebar: false))
        article?.click()
        if article == nil {
            attachText(String(app.debugDescription.prefix(40_000)), name: "\(stage)-\(sample.id)-unlocated-tree")
        }
        let defaultObservation = try observe(
            sample, stage: stage, method: "selected_article", in: app, plan: plan,
            feedSelected: feed != nil, articleSelected: article != nil
        )
        guard sample.id == "excerpt", article != nil, !defaultObservation.full_body_visible else {
            return [defaultObservation]
        }
        guard let method = openFullArticle(in: app, appName: plan.app, stage: stage) else {
            return [defaultObservation]
        }
        let pageObservation = try observe(
            sample, stage: stage, method: method, in: app, plan: plan,
            feedSelected: true, articleSelected: true
        )
        return [defaultObservation, pageObservation]
    }

    @MainActor
    func locateRow(in app: XCUIApplication, title: String, sidebar: Bool) throws -> XCUICoordinate? {
        for _ in 0..<5 {
            let window = mainWindow(in: app)
            let matching = app.staticTexts.matching(NSPredicate(
                format: "label BEGINSWITH[c] %@ OR title BEGINSWITH[c] %@ OR identifier == %@",
                title, title, title
            )).allElementsBoundByIndex
            if let element = matching.first(where: {
                guard $0.exists, $0.isHittable, window.frame.width > 0 else { return false }
                let midX = ($0.frame.midX - window.frame.minX) / window.frame.width
                return sidebar ? midX < 0.34 : midX >= 0.07 && midX < 0.64
            }) {
                return element.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
            }

            let key = textKey(title)
            let rows = try recognizedText(window.screenshot().pngRepresentation)
            if let row = rows.first(where: {
                let position = $0.1
                let inColumn = sidebar ? position.midX < 0.34 : position.midX < 0.64 && position.midX > 0.08
                let seeRow = position.midY < 0.93 && position.midY > 0.06
                return inColumn && seeRow && textKey($0.0).hasPrefix(key)
            }) {
                return rowCoordinate(in: app, box: row.1)
            }
            Thread.sleep(forTimeInterval: 0.6)
        }
        return nil
    }

    @MainActor
    private func openFullArticle(in app: XCUIApplication, appName: String, stage: String) -> String? {
        if appName == "vienna" {
            let changed = clickMenu(
                in: app, menu: "Folder", labels: ["Use Web Page for Articles"], evidenceName: stage + "-vienna-folder"
            )
            return changed ? "use_web_page_for_articles" : nil
        }

        let options = NSPredicate(
            format: "label CONTAINS[c] %@ OR title CONTAINS[c] %@ OR identifier CONTAINS[c] %@",
            "Reader View", "Reader View", "readerView"
        )
        let bars = app.toolbars.allElementsBoundByIndex
        for toolbar in bars {
            let buttons = toolbar.descendants(matching: .any).matching(options).allElementsBoundByIndex
            if let button = buttons.first(where: { $0.exists && $0.isEnabled && $0.isHittable }) {
                attachText(button.debugDescription, name: stage + "-reader-view-control")
                button.click()
                return "reader_view"
            }
        }
        let labels = ["Show Reader View", "Toggle Reader View", "Reader View"]
        for name in ["Article", "View"] {
            if clickMenu(in: app, menu: name, labels: labels, evidenceName: stage + "-reader-view-menu-" + name) {
                return "reader_view"
            }
        }
        return nil
    }

    @MainActor
    func clickMenu(in app: XCUIApplication, menu name: String, labels: [String], evidenceName: String) -> Bool {
        let menu = app.menuBars.firstMatch.menuBarItems[name]
        guard menu.exists else { return false }
        menu.click()
        attachText(String(menu.debugDescription.prefix(20_000)), name: evidenceName)
        let labels = labels.map(textKey)
        let items = menu.descendants(matching: .menuItem).allElementsBoundByIndex
        let action = items.first { item in
            item.isEnabled && [item.title, item.label, item.identifier].contains { value in
                let key = textKey(value)
                return labels.contains { key.hasPrefix($0) }
            }
        }
        if let action {
            action.click()
            return true
        }
        app.typeKey(XCUIKeyboardKey.escape, modifierFlags: [])
        return false
    }

    @MainActor
    private func observe(
        _ sample: OfflineSample, stage: String, method: String, in app: XCUIApplication, plan: OfflinePlan,
        feedSelected: Bool, articleSelected: Bool
    ) throws -> ReadingObservation {
        let prefix = "\(stage)-\(sample.id)-\(method)"
        let threshold = 150
        Thread.sleep(forTimeInterval: method == "selected_article" ? 2 : 4)
        try saveWindow(of: app, name: prefix + "-window", plan: plan)
        let window = mainWindow(in: app)
        let webViews = window.webViews.allElementsBoundByIndex
        let articlePane = webViews
            .filter { $0.exists && $0.isHittable && $0.frame.width > 120 && $0.frame.height > 120 }
            .max { $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height }
        if let articlePane {
            attachText(String(articlePane.debugDescription.prefix(22_000)), name: prefix + "-detail-tree")
        }
        let detailAX = articlePane.map { textKey($0.debugDescription) } ?? ""
        var files = [prefix + "-window.png"]
        var fullBodyVisible = false
        var excerptVisible = false
        var markerPixels = 0
        var text: [String] = []
        for index in 0..<3 {
            let frame = try captureFrame(sample, in: window, articlePane: articlePane,
                                         name: prefix + "-frame-\(index)", plan: plan)
            files.append(frame.file)
            text.append(contentsOf: frame.text)
            let visible = textKey(frame.text.joined(separator: " "))
            let body = textKey(sample.body)
            fullBodyVisible = fullBodyVisible || visible.contains(body)
            if let excerpt = sample.excerpt {
                let key = textKey(excerpt)
                excerptVisible = excerptVisible || visible.contains(key)
            }
            markerPixels = max(markerPixels, frame.markerPixels)
            if fullBodyVisible && markerPixels >= threshold { break }
            if index == 0 || articlePane == nil {
                // Give both the initial page and an image arriving late time to finish loading.
                Thread.sleep(forTimeInterval: 1.2)
            } else {
                articlePane?.scroll(byDeltaX: 0, deltaY: -140)
                Thread.sleep(forTimeInterval: 0.4)
            }
        }
        return ReadingObservation(
            stage: stage, sample: sample.id, method: method, selected_feed: feedSelected,
            selected_article: articleSelected, full_body_visible: fullBodyVisible,
            full_body_in_detail_accessibility_tree: detailAX.contains(textKey(sample.body)),
            excerpt_visible: excerptVisible,
            excerpt_in_detail_accessibility_tree: sample.excerpt.map { detailAX.contains(textKey($0)) } ?? false,
            image_marker_visible: markerPixels >= threshold, image_marker_pixels: markerPixels,
            detail_pane_identified: articlePane != nil, image_marker_threshold: threshold,
            evidence: files, visible_text: text
        )
    }

    @MainActor
    private func captureFrame(
        _ sample: OfflineSample, in window: XCUIElement, articlePane: XCUIElement?,
        name: String, plan: OfflinePlan
    ) throws -> ProofFrame {
        let element = articlePane ?? window
        let shot = element.screenshot()
        let data = shot.pngRepresentation
        let file = name + ".png"
        try data.write(to: plan.proofURL(file))
        let screenshotOCR = try recognizedText(data)
        let relevantText = articlePane != nil ? screenshotOCR.map { $0.0 }
            : screenshotOCR.filter { $0.1.midX > 0.60 }.map { $0.0 }
        let pixels = countMarkerPixels(in: data, marker: sample.marker, paneOnly: articlePane != nil)
        return ProofFrame(text: relevantText, markerPixels: pixels, file: file)
    }

    private func recognizedText(_ data: Data) throws -> [(String, CGRect)] {
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["en-US"]
        try VNImageRequestHandler(data: data).perform([request])
        return (request.results ?? []).compactMap { row in
            row.topCandidates(1).first.map { ($0.string, row.boundingBox) }
        }.sorted { $0.1.midY > $1.1.midY }
    }

    private func countMarkerPixels(in data: Data, marker: [Int], paneOnly: Bool) -> Int {
        guard marker.count == 3,
              let source = CGImageSourceCreateWithData(data as CFData, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil),
              let color = CGColorSpace(name: CGColorSpace.sRGB),
              let context = CGContext(data: nil, width: image.width, height: image.height, bitsPerComponent: 8,
                                      bytesPerRow: image.width * 4, space: color,
                                      bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return 0 }
        context.draw(image, in: CGRect(x: 0, y: 0, width: image.width, height: image.height))
        guard let bytes = context.data?.assumingMemoryBound(to: UInt8.self) else { return 0 }

        var count = 0
        let startX = paneOnly ? 0 : Int(Double(image.width) * 0.64)
        let tolerance = 15
        for y in stride(from: 0, to: image.height, by: 2) {
            for x in stride(from: startX, to: image.width, by: 2) {
                let offset = y * context.bytesPerRow + x * 4
                if abs(Int(bytes[offset]) - marker[0]) <= tolerance &&
                    abs(Int(bytes[offset + 1]) - marker[1]) <= tolerance &&
                    abs(Int(bytes[offset + 2]) - marker[2]) <= tolerance {
                    count += 1
                }
            }
        }
        return count
    }

    @MainActor
    func saveWindow(of app: XCUIApplication, name: String, plan: OfflinePlan) throws {
        let window = mainWindow(in: app)
        guard window.exists else { return }
        let shot = window.screenshot()
        try shot.pngRepresentation.write(to: plan.proofURL(name + ".png"))
        let artifact = XCTAttachment(screenshot: shot)
        artifact.name = "brew-" + name
        artifact.lifetime = .keepAlways
        add(artifact)
    }
}
