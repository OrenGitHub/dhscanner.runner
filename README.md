[![pylint](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/pylint.yaml/badge.svg)](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/pylint.yaml)
[![mypy](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/mypy.yaml/badge.svg)](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/mypy.yaml)
[![tests](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/tests.yaml/badge.svg)](https://github.com/OrenGitHub/dhscanner.vps/actions/workflows/tests.yaml)

## dhscanner.vps

optimized backend for dhscanner

## Installation

```bash
git clone --recurse-submodules https://github.com/OrenGitHub/dhscanner.runner.git
cd dhscanner.runner
cp .env.example .env    # fill in the values
pip install -r requirements.txt
```

Dhscanner installation comes in two flavors: [build from source](#build-from-source) or [prebuilt images](#prebuilt-images-1-2-3)

### Build from source

Safest, cross platform

```bash
#
# about 20 min. for cold start on a modern laptop
#
docker compose -f source.yaml up -d --build
```

### Prebuilt images <sup>[1](#note-1), [2](#note-2), [3](#note-3)</sup>

Fastest, x86-64 only

```bash
#
# about 3 min. on a modern laptop
#
docker compose -f prebuilt.yaml up -d
```

## Scan

Create the knowledge base

```bash
#
# about 2 min. per 1,000 files
#
python -m cli run --create_knowledge_base_from repo/to/scan --ignore_testing_code true
```

The scan prints the kb filename. Hand it to the LLM agents.

```bash
#
# about 2 min. per 100 endpoints
#
python -m agent.loop --use_kb kb_filename --num-agents 10 --model gpt-5.4-nano
```

---

<a id="note-1"></a><sup>1</sup> Haskell services are pulled from [Dockerhub](https://hub.docker.com/u/orenishdocker) as stripped binaries inside scratch images.

<a id="note-2"></a><sup>2</sup> For the exact details, see the GitHub Actions workflows: [parsers](https://github.com/OrenGitHub/dhscanner.service.parsers/blob/main/.github/workflows/build.yml), [codegen](https://github.com/OrenGitHub/dhscanner.service.codegen/blob/main/.github/workflows/main.yml), [kbgen](https://github.com/OrenGitHub/dhscanner.service.kbgen/blob/main/.github/workflows/build.yml) and [queryengine](https://github.com/OrenGitHub/dhscanner.service.queryengine/blob/main/.github/workflows/build.yaml).

<a id="note-3"></a><sup>3</sup> Don't like to run binaries you didn't build yourself ? We like you already ! Build them [from source](#build-from-source)
