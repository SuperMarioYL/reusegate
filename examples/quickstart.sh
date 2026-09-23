# What using ReuseGate looks like (run inside any Python/TS/Go repo):

reusegate scan                    # 49 files, 832 symbols -> .reusegate/inventory.json
reusegate install claude-code     # wires the PreToolUse hook into .claude/settings.json
reusegate report                  # attempts, verdicts and the full justification ledger
