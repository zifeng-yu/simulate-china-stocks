"""Plain text lines for the run home. The HTML caller escapes each line."""
def diagnostic_lines(projection):
    lines = []
    for row in projection.get("required_evidence", ()):
        scope = " / ".join(row["scope"])
        line = f"账户4待核 {scope} · {row['reason']}"
        if row.get("last_page") is not None:
            line += f" · 最近第{row['last_page']}页 {row.get('last_result') or ''}"
        if row.get("last_source_reason"):
            line += " " + row["last_source_reason"]
            if row.get("last_operation"):
                line += " / " + row["last_operation"]
        if row.get("pending_page") is not None:
            line += f" · 待取或复核第{row['pending_page']}页"
        for page in row.get("pages", ()):
            if page.get("processed") is not None:
                line += f" · {page.get('source') or ''} 已取{page['processed']}页"
                if page.get("expected") is not None:
                    line += f"/共{page['expected']}页"
        line += f" · 下次机会 {row.get('next_retry_at') or row.get('next_condition') or '待确认'}"
        if row.get("remaining_seconds") is not None:
            line += f" · 距{row['cutoff_at']}余{row['remaining_seconds']}秒（采样 {row['sampled_at']}）"
        lines.append(line)
    for row in projection.get("event_conflict_summary", ()):
        accounts = "、".join(row["affected_accounts"])
        unknown = "、".join(row["unknown_accounts"])
        impact = {"AFFECTED": "涉及账户 " + accounts,
                  "NO_EXPOSURE_IDENTIFIED": "本次核查账户在登记日无持仓，也无关联权益案"}.get(
                      row.get("impact_scope"), "账户影响待核")
        if unknown:
            impact += "，待核 " + unknown
        count = row.get("occurrences")
        lines.append(f"{row['code']} 权益冲突 · 登记日 {row.get('record_date') or '待核'} · "
                     f"同值已见{count if count is not None else '待核'}次 · {impact} · 最近 {row['last_seen_at']}")
    return lines
