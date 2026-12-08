import AppKit
import Vision
import XCTest

extension NativeOfflineTests {
    @MainActor
    func nativeMenu(_ app: XCUIApplication, section: String, prefixOptions: [String], operation: String? = nil) throws {
        let fileMenu = app.menuBars.firstMatch.menuBarItems[section]
        XCTAssertTrue(fileMenu.waitForExistence(timeout: 12), "No native menu: \(section)")
        fileMenu.click()
        let items = fileMenu.descendants(matching: .menuItem).allElementsBoundByIndex
        let names = items.map { item in
            [item.title, item.label, item.identifier].filter { !$0.isEmpty }
        }
        let op = operation ?? (prefixOptions.first?.lowercased().hasPrefix("import") == true ? "import" : "export")
        print("BREW_MENU_\(op): \(names)")
        attachText(String(fileMenu.debugDescription.prefix(25_000)), name: op + "-menu")
        let options = prefixOptions + (op == "import" ? ["Import Feeds"] : (op == "export" ? ["Export Feeds"] : []))
        let selected = zip(items, names).first { item, attributes in
            item.isEnabled && attributes.contains { name in
                options.contains { name.lowercased().hasPrefix($0.lowercased()) }
            }
        }?.0
        try XCTUnwrap(selected, "Native item missing or disabled: \(options). Saw: \(names)").click()
    }

    @MainActor
    func paste(_ value: String, into element: XCUIElement) {
        let board = NSPasteboard.general
        board.clearContents()
        board.setString(value, forType: .string)
        element.typeKey("v", modifierFlags: [.command])
    }

    @MainActor
    func goToPath(_ path: String, in app: XCUIApplication) {
        app.typeKey("g", modifierFlags: [.command, .shift])
        Thread.sleep(forTimeInterval: 0.6)
        app.typeKey("a", modifierFlags: [.command])
        paste(path, into: app)
        Thread.sleep(forTimeInterval: 0.9)
        app.typeKey(XCUIKeyboardKey.return, modifierFlags: [])
        Thread.sleep(forTimeInterval: 0.8)
    }

    @MainActor
    func chooseInput(in app: XCUIApplication, path: String) throws {
        let button = namedButton(app, options: ["Open", "Import", "Import OPML"])
        if !button.waitForExistence(timeout: 7) {
            let chooser = app.buttons["Choose File"].firstMatch
            if chooser.exists && chooser.isEnabled { chooser.click() }
        }
        XCTAssertTrue(button.waitForExistence(timeout: 10), "Native file open dialog did not appear")
        goToPath(path, in: app)
        attachText(String(app.debugDescription.prefix(38_000)), name: "file-chooser")
        if button.exists && button.isEnabled {
            app.typeKey(XCUIKeyboardKey.return, modifierFlags: [])
        }
    }

    @MainActor
    func dismissFirstRunIfPresent(in app: XCUIApplication) {
        let options = ["Don't Check", "Don’t Check", "Check Manually", "Not Now", "Maybe Later", "Skip", "Continue", "OK"]
        for _ in 0..<3 {
            let scoped = [app.sheets.firstMatch, app.dialogs.firstMatch] + app.windows.allElementsBoundByIndex
            for area in scoped where area.exists {
                let button = namedButton(area, options: options)
                if button.exists && button.isEnabled && button.isHittable { button.click() }
            }
            Thread.sleep(forTimeInterval: 0.25)
        }
    }

    @MainActor
    func finishImportIfPresent(in app: XCUIApplication) {
        Thread.sleep(forTimeInterval: 2)
        for label in ["OK", "Done"] {
            let candidates = [namedButton(app.sheets.firstMatch, options: [label]),
                              namedButton(app.dialogs.firstMatch, options: [label])]
            for button in candidates where button.exists && button.isEnabled {
                button.click()
                return
            }
        }
    }

    @MainActor
    func namedButton(_ element: XCUIElement, options: [String]) -> XCUIElement {
        element.buttons.matching(NSPredicate(format: "label IN %@ OR title IN %@", options, options)).firstMatch
    }

    @MainActor
    func expandSidebar(in app: XCUIApplication) {
        for _ in 0..<4 {
            let triangles = app.outlines.firstMatch.descendants(matching: .disclosureTriangle).allElementsBoundByIndex
            var expanded = false
            for triangle in triangles.prefix(20) where triangle.exists && triangle.isHittable {
                if let value = triangle.value as? NSNumber, value.intValue == 0 {
                    triangle.click()
                    expanded = true
                } else if let value = triangle.value as? String, value == "0" {
                    triangle.click()
                    expanded = true
                }
            }
            if !expanded { break }
        }
    }

    @MainActor
    func sidebarText(in app: XCUIApplication) throws -> [(String, CGRect)] {
        let window = mainWindow(in: app)
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["en-US"]
        let input = VNImageRequestHandler(data: window.screenshot().pngRepresentation)
        try input.perform([request])
        return (request.results ?? []).compactMap { row in
            guard row.boundingBox.midX < 0.32, row.boundingBox.midY < 0.93,
                  row.boundingBox.midY > 0.09, let text = row.topCandidates(1).first else { return nil }
            return (text.string, row.boundingBox)
        }.sorted { $0.1.midY > $1.1.midY }
    }

    func textKey(_ value: String) -> String {
        value.lowercased().filter { $0.isLetter || $0.isNumber }
    }

    @MainActor
    func rowCoordinate(in app: XCUIApplication, box: CGRect) -> XCUICoordinate {
        mainWindow(in: app).coordinate(withNormalizedOffset: CGVector(dx: box.midX, dy: 1 - box.midY))
    }

    @MainActor
    func removeDefaultFeeds(from app: XCUIApplication, kind: String) throws {
        Thread.sleep(forTimeInterval: 1.0)
        let vienna = kind == "vienna"
        let starterNames = vienna
            ? ["It's Nice That", "Nomadic Matt", "Xkcd", "Vienna Support", "A Working Library",
               "Vienna Developer Blog", "Cool Hunting", "BBC World News", "Amusing Planet",
               "Ars Technica", "Six Colors", "Apple News", "Kottke", "Astronomy Picture of the Day"]
            : ["Craig Hockenberry", "Daring Fireball", "inessential", "Jason Kottke", "Julia Evans",
               "Manton Reece", "Michael Tsai", "NetNewsWire Blog", "Scripting News", "Six Colors"]
        let starting = try sidebarText(in: app)
        let starterKeys = starterNames.map(textKey)
        func isStarter(_ row: (String, CGRect)) -> Bool {
            let key = textKey(row.0)
            return starterKeys.contains { key.contains($0) }
        }
        let starters = starting.filter(isStarter)
        XCTAssertGreaterThanOrEqual(starters.count, starterNames.count - 2,
                                    "The standard starter subscription block could not be located")
        let top = try XCTUnwrap(starters.first)
        let bottom = try XCTUnwrap(starters.last)
        attachText(starting.map { $0.0 }.joined(separator: "\n"), name: "default-sidebar")
        rowCoordinate(in: app, box: top.1).click()
        XCUIElement.perform(withKeyModifiers: [.shift]) {
            rowCoordinate(in: app, box: bottom.1).click()
        }
        try nativeMenu(app, section: vienna ? "Folder" : "Edit", prefixOptions: ["Delete"], operation: "clear")
        Thread.sleep(forTimeInterval: 0.7)
        let options = ["Delete", "Remove", "Unsubscribe"]
        let dialogs = [app.sheets.firstMatch, app.dialogs.firstMatch]
        for dialog in dialogs where dialog.exists {
            let action = namedButton(dialog, options: options)
            if action.exists && action.isEnabled && action.isHittable {
                action.click()
                break
            }
        }
        Thread.sleep(forTimeInterval: 1.2)
        let cleared = try sidebarText(in: app)
        attachText(cleared.map { $0.0 }.joined(separator: "\n"), name: "before-import-sidebar")
        XCTAssertFalse(cleared.contains(where: isStarter),
                       "Starter subscriptions remain in the isolated profile: \(cleared.map { $0.0 })")
        XCTAssertTrue(cleared.contains { textKey($0.0).contains(vienna ? "unreadarticles" : "allunread") },
                      "Cleared account sidebar was not legible")
    }

    @MainActor
    func mainWindow(in app: XCUIApplication) -> XCUIElement {
        let named = app.windows.matching(identifier: "mainWindow").firstMatch
        return named.exists ? named : app.windows.firstMatch
    }

    func attachText(_ text: String, name: String) {
        let artifact = XCTAttachment(string: text)
        artifact.name = "brew-" + name
        artifact.lifetime = .keepAlways
        add(artifact)
    }
}
