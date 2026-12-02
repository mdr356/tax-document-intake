# Run from the project root. AWS commands use your current credentials: set AWS_PROFILE first.
PY  := .venv/bin/python
TF  := terraform -chdir=infra/terraform
OUT := .build/lambda

.PHONY: test serve build deploy purge destroy url

test:
	$(PY) -m pytest && .venv/bin/ruff check .

serve:            ## the trial page on this machine, simulated reader
	$(PY) -m taxdoc_intake serve

build:            ## the Lambda package: our code plus Linux builds of its dependencies
	rm -rf $(OUT) && mkdir -p $(OUT)
	$(PY) -m pip install --quiet --target $(OUT) --platform manylinux2014_x86_64 \
		--implementation cp --python-version 3.12 --only-binary=:all: --upgrade --index-url https://pypi.org/simple \
		"anthropic>=1.0" "pypdf>=5.0"
	cp -R src/taxdoc_intake $(OUT)/
	find $(OUT) -name __pycache__ -type d -prune -exec rm -rf {} +

deploy: build     ## create or update everything in your AWS account
	$(TF) init -input=false
	$(TF) apply
	@$(MAKE) --no-print-directory url

url:              ## the link and access code to share
	@echo "Trial page:  $$($(TF) output -raw trial_url)"
	@echo "Access code: $$($(TF) output -raw access_code)"

purge:            ## delete every uploaded and staged file now
	$(PY) -m taxdoc_intake purge --bucket "$$($(TF) output -raw data_bucket)"

destroy:          ## remove everything this project created in AWS, files included
	$(TF) destroy
