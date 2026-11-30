PYTHON ?= python

.PHONY: all setup test

all: setup
	$(PYTHON) -m src.reproduce

setup:
	$(PYTHON) -m pip install -r requirements.txt

test:
	$(PYTHON) -m pytest tests/ -v