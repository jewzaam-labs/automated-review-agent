.PHONY: check help
.DEFAULT_GOAL := check

check:  ## Parse and lint every PowerShell script, compile every Python script
	powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File tests/parse.ps1
	powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File tests/lint.ps1
	python -m py_compile tools/*.py

help:  ## Show targets
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST)
