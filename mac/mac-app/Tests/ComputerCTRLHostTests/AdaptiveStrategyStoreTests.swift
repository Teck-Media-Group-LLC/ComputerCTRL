import Foundation
import XCTest
@testable import ComputerCTRLHost

final class AdaptiveStrategyStoreTests: XCTestCase {
    private func isolatedStore() -> (AdaptiveStrategyStore, UserDefaults, String) {
        let suite = "ComputerCTRLHostTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        return (AdaptiveStrategyStore(defaults: defaults), defaults, suite)
    }

    func testDeterministicFailureDemotesThenExpires() {
        let (store, defaults, suite) = isolatedStore()
        defer { defaults.removePersistentDomain(forName: suite) }
        store.record(
            bundleIdentifier: "com.example.editor",
            role: "text",
            action: "set_value",
            strategy: "ax_direct",
            success: false,
            latencyMs: 12,
            failureCode: "SET_VALUE_NOT_APPLIED",
            now: 1_000
        )
        XCTAssertTrue(store.shouldAvoid(
            bundleIdentifier: "com.example.editor",
            role: "text",
            action: "set_value",
            strategy: "ax_direct",
            now: 1_001
        ))
        XCTAssertFalse(store.shouldAvoid(
            bundleIdentifier: "com.example.editor",
            role: "text",
            action: "set_value",
            strategy: "ax_direct",
            now: 1_000 + 86_401
        ))
    }

    func testRecoveryMetricsPersistWithoutContent() throws {
        let (store, defaults, suite) = isolatedStore()
        defer { defaults.removePersistentDomain(forName: suite) }
        store.record(
            bundleIdentifier: "com.example.editor",
            role: "search text field",
            action: "set_value",
            strategy: "focused_exact_replace",
            success: true,
            latencyMs: 42,
            recovered: true
        )
        let summary = store.summary()
        XCTAssertEqual(summary["profileCount"] as? Int, 1)
        XCTAssertEqual(summary["recoveries"] as? Int, 1)
        XCTAssertEqual(summary["contentStored"] as? Bool, false)
        let data = try XCTUnwrap(defaults.data(forKey: "adaptiveStrategyProfilesV1"))
        let persisted = String(decoding: data, as: UTF8.self)
        XCTAssertFalse(persisted.contains("typed secret"))

        let reloaded = AdaptiveStrategyStore(defaults: defaults)
        XCTAssertEqual(reloaded.summary()["successes"] as? Int, 1)
        reloaded.clear()
        XCTAssertEqual(reloaded.summary()["profileCount"] as? Int, 0)
    }

    func testProfilesAreBoundedAndOldEntriesExpire() throws {
        let name = "ComputerCTRLTests-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        let store = AdaptiveStrategyStore(
            defaults: defaults,
            storageKey: "profiles",
            maxProfiles: 2,
            retentionSeconds: 86_400
        )
        let base = Date().timeIntervalSince1970
        for index in 0..<3 {
            store.record(
                bundleIdentifier: "com.example.\(index)", role: "button",
                action: "click", strategy: "ax", success: true,
                latencyMs: 1, now: base + Double(index)
            )
        }
        XCTAssertEqual(store.summary()["profileCount"] as? Int, 2)
        store.record(
            bundleIdentifier: "com.example.fresh", role: "button",
            action: "click", strategy: "ax", success: true,
            latencyMs: 1, now: base + 2 * 86_400
        )
        XCTAssertEqual(store.summary()["profileCount"] as? Int, 1)
    }
}
