.PHONY: check help
.DEFAULT_GOAL := check

check:  ## Parse every PowerShell script, compile every Python script
	powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File tests/parse.ps1
	python -m py_compile tools/*.py

help:  ## Show targets
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST)
