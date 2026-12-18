.PHONY: check

check:
	./check

.PHONY: test-e2e test-e2e-single
test-e2e: test-e2e-single test-e2e-multi test-e2e-backup

test-e2e-single:
	uv run --locked --group e2e python tests/e2e/single_account.py -v

.PHONY: test-e2e-multi
test-e2e-multi:
	uv run --locked --group e2e python tests/e2e/multi_account.py -v

.PHONY: test-e2e-transfer
test-e2e-transfer:
	uv run --locked --group e2e python tests/e2e/transfer.py -v

.PHONY: test-e2e-backup
test-e2e-backup:
	uv run --locked --group e2e python tests/e2e/backup_flow.py -v
