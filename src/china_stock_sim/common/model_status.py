"""Labels for recorded model-planning states."""
def model_label(record):
    if not isinstance(record, dict):
        return None
    label = {'MODEL_FAILED': '模型规划失败，尚未冻结', 'RETRY_AUTHORIZED': '已授权模型续办，尚未冻结',
             'PREPARED': '模型决策已准备，尚未冻结', 'WAITING_VALIDATION': '模型输出待校验，尚未冻结',
             'PROPOSED': '模型提案待冻结', 'MODEL_EVIDENCE_UNKNOWN': '模型续办或尝试记录待核'}.get(record.get('state'))
    if label and type(record.get('attempts_used')) is int and type(record.get('total_attempt_limit')) is int:
        return f"{label}（已用 {record['attempts_used']}/{record['total_attempt_limit']} 次）"
    return label
