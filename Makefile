.PHONY: check

check:
	./check

.PHONY: test-e2e test-e2e-single
test-e2e: test-e2e-single test-e2e-multi

test-e2e-single:
	python3 tests/e2e/single_account.py -v

.PHONY: test-e2e-multi
test-e2e-multi:
	python3 tests/e2e/multi_account.py -v
