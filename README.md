[![pylint](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/pylint.yaml/badge.svg)](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/pylint.yaml)
[![mypy](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/mypy.yaml/badge.svg)](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/mypy.yaml)
[![tests](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/tests.yaml/badge.svg)](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/tests.yaml)

## dhscanner.vps

optimized backend for dhscanner

## install

```bash
git clone --recurse-submodules https://github.com/OrenGitHub/dhscanner.runner.git
cd dhscanner.runner
cp .env.example .env    # fill in the values
pip install -r requirements.txt

# x86-64 only
docker compose -f prebuilt.yaml up -d

# any machine, including Apple Silicon Macs
docker compose -f source.yaml up -d --build

# the same in both modes
python -m cli run --create_knowledge_base_from repo/to/scan --ignore_testing_code true
```
