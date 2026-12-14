import Foundation

struct StatusReason: Codable {
    let code: String
    let message: String
}

struct AccountReadiness: Codable {
    let account_id: String
    let ready: Bool
    let plan_verified: Bool?
    let summary: String
    let reasons: [StatusReason]
    let account_revision: Int?
    let report_revision: Int?
    let reviewed_at: String?
    let market_watermark: String?
    let scope: String?
}

struct Revision: Codable {
    let account: String
    let ledger: Int
    let report: Int
    init(from decoder: Decoder) throws {
        var fields = try decoder.unkeyedContainer()
        account = try fields.decode(String.self); ledger = try fields.decode(Int.self); report = try fields.decode(Int.self)
        guard fields.isAtEnd, ledger >= 0, report >= 0 else { throw ProbeFailure("INVALID_REVISIONS") }
    }
    func encode(to encoder: Encoder) throws {
        var fields = encoder.unkeyedContainer(); try fields.encode(account); try fields.encode(ledger); try fields.encode(report)
    }
}
struct DeliveryScope: Codable {
    let shutdown_ready: Bool?
    let complete: Bool?
    let coverage_complete: Bool?
    let generation: String?
    let necessary_end_at: String?
    let ready_after: String?
    let delivery_versions: [Revision]?
    let pending_count: Int?
}
struct NativeContext: Codable {
    let expected_accounts: [String]
    let sampled_at: String
    let daytime: Bool
    let business_session: String
    let target_session: String
    let expires_at: String
    let delivery: DeliveryScope?
    enum CodingKeys: String, CodingKey { case expected_accounts, sampled_at, daytime, business_session, target_session, expires_at, delivery }
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        expected_accounts = try c.decode([String].self, forKey: .expected_accounts); daytime = try c.decode(Bool.self, forKey: .daytime)
        business_session = try c.decode(String.self, forKey: .business_session); target_session = try c.decode(String.self, forKey: .target_session)
        sampled_at = try c.decode(String.self, forKey: .sampled_at); expires_at = try c.decode(String.self, forKey: .expires_at)
        delivery = try? c.decode(DeliveryScope.self, forKey: .delivery)
    }
}

struct ReadinessPayload: Codable {
    let schema_version: Int
    let state: String
    let label: String
    let business_session: String?
    let target_session: String?
    let sampled_at: String
    let expires_at: String
    let accounts: [AccountReadiness]
    let primary_state: String?
    let strategy_four: AccountReadiness?
    let reasons: [StatusReason]
    let optional_work: [String]
    let financial_ready: Bool?
    let shutdown_scope: String?
    let shutdown_generation: String?
    let last_delivered_at: String?
    let net_timing_label: String?
    let archive_target: String?
    // Set only after decoding the independent local scope, never trust a probe-supplied field.
    var nativeContext: NativeContext? = nil
}

enum StatusModel {
    static let maximumBytes = 256 * 1024
    static let states: Set<String> = ["READY", "WORKING", "WAITING", "BLOCKED", "UNKNOWN"]
    static let accounts: Set<String> = ["S1", "S1-LT", "LLM"]

    static func timestamp(_ value: String) -> Date? {
        let format = ISO8601DateFormatter()
        format.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let result = format.date(from: value) { return result }
        format.formatOptions = [.withInternetDateTime]
        return format.date(from: value)
    }

    static func issue(_ value: ReadinessPayload, now: Date) -> String? {
        guard value.schema_version == 1, states.contains(value.state) else { return "INVALID_SCHEMA" }
        guard let sampled = timestamp(value.sampled_at), let expires = timestamp(value.expires_at),
              sampled <= now, expires > sampled, expires.timeIntervalSince(sampled) <= 90.01
        else { return "INVALID_CLOCK" }
        guard now < expires else { return "EXPIRED" }
        guard value.accounts.count <= 3, Set(value.accounts.map { $0.account_id }).count == value.accounts.count,
              value.accounts.allSatisfy({ accounts.contains($0.account_id) }) else { return "INVALID_ACCOUNTS" }
        if let extra = value.strategy_four {
            guard let primary = value.primary_state, states.contains(primary),
                  !extra.account_id.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                  extra.account_id.count <= 256, !accounts.contains(extra.account_id)
            else { return "INVALID_ACCOUNTS" }
            if value.state == "READY" && (!extra.ready || primary != "READY") { return "INCOMPLETE_READY" }
        } else if value.primary_state != nil {
            return "INVALID_ACCOUNTS"
        }
        if value.state == "READY" {
            guard Set(value.accounts.map { $0.account_id }) == accounts,
                  value.accounts.allSatisfy({ $0.ready && $0.reasons.isEmpty }), value.reasons.isEmpty,
                  value.strategy_four?.reasons.isEmpty != false,
                  validDay(value.business_session), validDay(value.target_session),
                  value.business_session! < value.target_session!
            else { return "INCOMPLETE_READY" }
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = TimeZone(identifier: "Asia/Shanghai")!
            let day = calendar.startOfDay(for: sampled)
            let tomorrow = calendar.date(byAdding: .day, value: 1, to: day)!
            let format = DateFormatter(); format.timeZone = calendar.timeZone
            format.locale = Locale(identifier: "en_US_POSIX"); format.dateFormat = "yyyy-MM-dd"
            let today = format.string(from: sampled)
            var boundaries = [tomorrow]
            // D and N are the backend's verified trading days. Intervening holiday/weekend
            // dates have no trading-day cutoff; their lease still ends at midnight.
            if today == value.business_session || today == value.target_session {
                boundaries += [calendar.date(bySettingHour: 9, minute: 0, second: 0, of: day)!,
                    calendar.date(bySettingHour: 18, minute: 10, second: 0, of: day)!]
            }
            guard expires <= boundaries.filter({ $0 > sampled }).min()! else {
                return "CROSSES_DAY_BOUNDARY"
            }
            let opening = calendar.date(bySettingHour: 18, minute: 10, second: 0, of: day)!
            guard today != value.business_session || sampled >= opening else { return "INVALID_TARGET_DAY" }
            guard value.business_session! <= today, value.target_session! >= today,
                  value.target_session! != today || calendar.component(.hour, from: sampled) < 9
            else { return "INVALID_TARGET_DAY" }
        }
        return nil
    }

    static func validateScope(_ value: ReadinessPayload, context: NativeContext) throws {
        let ids = value.accounts.map { $0.account_id } + (value.strategy_four.map { [$0.account_id] } ?? [])
        guard ids.sorted() == context.expected_accounts.sorted(), !context.daytime,
              value.business_session == context.business_session, value.target_session == context.target_session,
              timestamp(value.sampled_at) == timestamp(context.sampled_at),
              let expiry = timestamp(value.expires_at), let limit = timestamp(context.expires_at), expiry <= limit
        else { throw ProbeFailure("INVALID_NATIVE_SCOPE") }
    }

    static func decode(_ data: Data, now: Date) throws -> ReadinessPayload {
        guard data.count <= maximumBytes else { throw ProbeFailure("OUTPUT_LIMIT") }
        let value: ReadinessPayload
        do { value = try JSONDecoder().decode(ReadinessPayload.self, from: data) }
        catch { throw ProbeFailure("INVALID_JSON") }
        if let code = issue(value, now: now) { throw ProbeFailure(code) }
        return value
    }

    static func validDay(_ value: String?) -> Bool {
        guard let value = value, value.count == 10 else { return false }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "yyyy-MM-dd"
        formatter.isLenient = false
        return formatter.date(from: value).map { formatter.string(from: $0) == value } ?? false
    }

    static func timingLines(_ value: ReadinessPayload) -> [String] {
        let duration = String((value.net_timing_label ?? "业务净用时待核，缺本目标计时证据").prefix(160))
        if let target = value.target_session { return [duration, "计划冻结截止 " + target + " 09:00"] }
        return [duration]
    }

    static func tradingReady(_ value: ReadinessPayload) -> Bool {
        guard (value.financial_ready == true || ["READY", "WORKING"].contains(value.state)), validDay(value.business_session),
              validDay(value.target_session), value.business_session! < value.target_session!,
              let extra = value.strategy_four, !accounts.contains(extra.account_id),
              Set(value.accounts.map { $0.account_id }) == accounts, value.accounts.count == accounts.count
        else { return false }
        return (value.accounts + [extra]).allSatisfy { $0.ready && $0.reasons.isEmpty }
    }

    static func archiveTitle(_ value: ReadinessPayload) -> String? {
        guard value.state == "WORKING", let target = value.target_session,
              let archive = value.archive_target, validDay(target), validDay(archive), archive <= target
        else { return nil }
        return archive < target ? "历史归档复验中" : "本期恢复点复验中"
    }

    static func label(state: String, payload: ReadinessPayload?) -> String {
        switch state {
        case "READY": return payload?.shutdown_scope == "THREE_ACCOUNT_FINANCIAL" ? "三户交易就绪" : "可关机"
        case "WAITING" where payload?.financial_ready == true: return "本期交付待办"
        case "UNKNOWN" where payload?.financial_ready == true: return "本期交付待核"
        case "WORKING": return "业务处理中"
        case "WAITING": return "尚未就绪"
        case "BLOCKED": return "需要处理"
        default:
            return payload?.state == "UNKNOWN" && payload?.label == "待晚间" ? "待晚间" : "待核查"
        }
    }
}

struct ProbeFailure: Error {
    let code: String
    let diagnostic: [String]
    init(_ code: String, diagnostic: [String] = []) { self.code = code; self.diagnostic = diagnostic }
}

struct ProbeGate {
    private(set) var generation = 0
    private(set) var sleeping = false
    private(set) var inFlight = false
    mutating func invalidate() { generation += 1 }
    mutating func sleep() { sleeping = true; invalidate() }
    mutating func wake() { sleeping = false; invalidate() }
    mutating func begin() -> Int? {
        guard !sleeping && !inFlight else { return nil }
        inFlight = true
        return generation
    }
    mutating func complete(_ token: Int) -> Bool {
        inFlight = false
        return !sleeping && token == generation
    }
}
