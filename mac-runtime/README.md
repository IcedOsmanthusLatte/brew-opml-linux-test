# Native macOS offline reading test

Use a disposable Apple Silicon macOS runner with one fresh job per app, mode and repeat. The project pins the same signed releases already used in the native OPML test, NetNewsWire 7.3.1 and Vienna 3.10.8. Setup removes bundled starter sources using each reader's own menu and imports two synthetic local feeds. No account or public content is required.

From the repository root, with the fixture server starting fresh on port 18765:

```sh
export BREW_OFFLINE_PROOF_DIR=/tmp/brew-mac-offline/proof
mkdir -p "$BREW_OFFLINE_PROOF_DIR"
python3 mac-runtime/fixture/serve.py --log "$BREW_OFFLINE_PROOF_DIR/fixture-requests.jsonl" &
curl --fail --retry 10 --retry-connrefused http://127.0.0.1:18765/health
bash mac-runtime/stage.sh netnewswire refresh 1
cd mac-runtime
xcodegen generate
xcodebuild test -project BrewOffline.xcodeproj -scheme BrewOffline \
  -destination 'platform=macOS,arch=arm64' -parallel-testing-enabled NO \
  -derivedDataPath "$RUNNER_TEMP/brew-offline-build" \
  -resultBundlePath "$RUNNER_TEMP/brew-offline.xcresult" CODE_SIGN_IDENTITY=-
```

Use each combination of `netnewswire|vienna`, `refresh|preread`, and `1|2`. The runner should copy the temporary proof folder into its artifacts and export XCTest attachments on success or failure. XCTest attachments are retained even if the UI runner disallows writing directly to the proof folder. Direct screenshots, versions, source signatures, the run config, and the pre-cutoff and full request logs accompany `reading-observations.json`. If a row cannot be located, refer to its accessibility tree in the XCTest report.

- Refresh mode does not select either article before the outage. Vienna uses its native Refresh All Subscriptions command from a neutral pane. Request logs show any client prefetching that happened during normal feed import or refresh.
- Pre-read mode opens each article before the outage and captures its displayed text and image. It tries NetNewsWire Reader View or Vienna's Folder → Use Web Page for Articles for an excerpt that lacks its full text.
- Vienna pre-read captures the reopened window before selecting an item. When reopening the excerpt, it leaves the prior web-page setting in place to evaluate that same choice after restart.
- Each test closes the local fixture listener, verifies that the health, feed, original article, and image URLs refuse connections in two passes, then quits and reopens the reader before recording the same items. Internet access outside the fixture is unaffected.
- Visible body text comes from screenshot OCR. Accessibility-tree matches are recorded separately. For each marker PNG, in-pane screenshot pixels provide positive evidence independently of alt text; the screenshot also needs visual review. Missing marker pixels alone are inconclusive if the screenshot has cropped content, the expected pane cannot be located or the image was never seen in an appropriate online control.
- NetNewsWire documents using Feedbin's service for Reader View. The hosted service cannot reach this job's private loopback. If the excerpt's online full body cannot be shown, mark the pre-read/offline full-article result unavailable for this fixture and do not generalize it to public sites or to the app's cache. A matching online proof is a prerequisite for interpreting an offline pre-read miss.

References for the available reading controls

- [NetNewsWire Reader View FAQ](https://netnewswire.com/frequently-asked-questions.html)
- [Vienna Changelog](https://github.com/ViennaRSS/vienna-rss/blob/master/CHANGELOG.md)
