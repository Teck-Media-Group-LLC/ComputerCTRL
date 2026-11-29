import Foundation

struct AdaptiveStrategyStats: Codable, Equatable {
    var attempts = 0
    var successes = 0
    var failures = 0
    var recoveries = 0
    var consecutiveFailures = 0
    var latencyEWMA = 0.0
    var lastFailureCode: String?
    var updatedAt = 0.0
}

/// Privacy-safe capability memory. Keys contain only a bundle identifier, an
/// accessibility role, an action family, and a built-in strategy name. UI
/// labels, values, screenshots, and typed text are never persisted.
final class AdaptiveStrategyStore {
    private let defaults: UserDefaults
    private let storageKey: String
    private let maxProfiles: Int
    private let retentionSeconds: TimeInterval
    private let lock = NSLock()
    private var profiles: [String: AdaptiveStrategyStats]

    init(
        defaults: UserDefaults = .standard,
        storageKey: String = "adaptiveStrategyProfilesV1",
        maxProfiles: Int = 256,
        retentionSeconds: TimeInterval = 90 * 86_400
    ) {
        self.defaults = defaults
        self.storageKey = storageKey
        self.maxProfiles = max(1, maxProfiles)
        self.retentionSeconds = max(86_400, retentionSeconds)
        if let data = defaults.data(forKey: storageKey),
           let decoded = try? JSONDecoder().decode([String: AdaptiveStrategyStats].self, from: data) {
            profiles = decoded
        } else {
            profiles = [:]
        }
        pruneLocked(now: Date().timeIntervalSince1970)
    }

    func record(
        bundleIdentifier: String,
        role: String,
        action: String,
        strategy: String,
        success: Bool,
        latencyMs: Double,
        failureCode: String? = nil,
        recovered: Bool = false,
        now: TimeInterval = Date().timeIntervalSince1970
    ) {
        let key = profileKey(
            bundleIdentifier: bundleIdentifier,
            role: role,
            action: action,
            strategy: strategy
        )
        lock.lock(); defer { lock.unlock() }
        var value = profiles[key] ?? AdaptiveStrategyStats()
        value.attempts += 1
        if success {
            value.successes += 1
            value.consecutiveFailures = 0
            value.lastFailureCode = nil
        } else {
            value.failures += 1
            value.consecutiveFailures += 1
            value.lastFailureCode = sanitizedCode(failureCode)
        }
        if recovered { value.recoveries += 1 }
        let boundedLatency = max(0, min(120_000, latencyMs))
        value.latencyEWMA = value.attempts == 1
            ? boundedLatency
            : value.latencyEWMA * 0.75 + boundedLatency * 0.25
        value.updatedAt = now
        profiles[key] = value
        pruneLocked(now: now)
        persistLocked()
    }

    /// Demote a strategy after one deterministic first-use failure, or two
    /// consecutive failures after it has succeeded. Retry after 24 hours so
    /// application updates can heal a previously broken capability.
    func shouldAvoid(
        bundleIdentifier: String,
        role: String,
        action: String,
        strategy: String,
        now: TimeInterval = Date().timeIntervalSince1970
    ) -> Bool {
        let key = profileKey(
            bundleIdentifier: bundleIdentifier,
            role: role,
            action: action,
            strategy: strategy
        )
        lock.lock(); defer { lock.unlock() }
        guard let value = profiles[key], now - value.updatedAt < 86_400 else { return false }
        return (value.successes == 0 && value.failures >= 1) || value.consecutiveFailures >= 2
    }

    func summary() -> JSONObject {
        lock.lock(); defer { lock.unlock() }
        let priorCount = profiles.count
        pruneLocked(now: Date().timeIntervalSince1970)
        if profiles.count != priorCount { persistLocked() }
        let values = Array(profiles.values)
        return [
            "profileCount": values.count,
            "attempts": values.reduce(0) { $0 + $1.attempts },
            "successes": values.reduce(0) { $0 + $1.successes },
            "failures": values.reduce(0) { $0 + $1.failures },
            "recoveries": values.reduce(0) { $0 + $1.recoveries },
            "capacity": maxProfiles,
            "retentionDays": Int(retentionSeconds / 86_400),
            "contentStored": false,
        ]
    }

    func clear() {
        lock.lock(); defer { lock.unlock() }
        profiles.removeAll()
        defaults.removeObject(forKey: storageKey)
    }

    func stats(
        bundleIdentifier: String,
        role: String,
        action: String,
        strategy: String
    ) -> AdaptiveStrategyStats? {
        let key = profileKey(
            bundleIdentifier: bundleIdentifier,
            role: role,
            action: action,
            strategy: strategy
        )
        lock.lock(); defer { lock.unlock() }
        return profiles[key]
    }

    private func profileKey(
        bundleIdentifier: String,
        role: String,
        action: String,
        strategy: String
    ) -> String {
        [bundleIdentifier, role, action, strategy]
            .map { $0.replacingOccurrences(of: "|", with: "_") }
            .joined(separator: "|")
    }

    private func sanitizedCode(_ code: String?) -> String? {
        guard let code else { return nil }
        let safe = code.uppercased().filter { $0.isLetter || $0.isNumber || $0 == "_" }
        return safe.isEmpty ? nil : String(safe.prefix(80))
    }

    private func persistLocked() {
        if let data = try? JSONEncoder().encode(profiles) {
            defaults.set(data, forKey: storageKey)
        }
    }

    private func pruneLocked(now: TimeInterval) {
        let cutoff = now - retentionSeconds
        profiles = profiles.filter { $0.value.updatedAt >= cutoff }
        guard profiles.count > maxProfiles else { return }
        let overflow = profiles.count - maxProfiles
        let oldest = profiles.sorted { $0.value.updatedAt < $1.value.updatedAt }.prefix(overflow)
        for item in oldest { profiles.removeValue(forKey: item.key) }
    }
}
