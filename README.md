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
```

Dhscanner installation comes in two flavors: [build from source](#build-from-source--safest-cross-platform-) or [prebuilt images](#prebuilt-images-1-2--fastest-x86-64-only-)

### Build from source ( safest, cross platform )

About 20 min. for cold start on a modern laptop

```bash
docker compose -f source.yaml up -d --build
```

### Prebuilt images <sup>[1](#note-1), [2](#note-2)</sup> ( fastest, x86-64 only )

```bash
docker compose -f prebuilt.yaml up -d
```

## scan

Create the knowledge base ( about 2 min. per 1,000 files )

```bash
python -m cli run --create_knowledge_base_from repo/to/scan --ignore_testing_code true
```

The scan prints the kb filename. Hand it to the LLM agent loop:

```bash
python -m agent.loop --use_kb kb_filename --num-agents 10 --model gpt-5.4-nano
```

---

<a id="note-1"></a><sup>1</sup> The Haskell services are pulled from [Dockerhub](https://hub.docker.com/u/orenishdocker) as stripped binaries, built by each repo's public GitHub Actions workflow ( see: [parsers](https://github.com/OrenGitHub/dhscanner.service.parsers/blob/main/.github/workflows/build.yml), [codegen](https://github.com/OrenGitHub/dhscanner.service.codegen/blob/main/.github/workflows/main.yml), [kbgen](https://github.com/OrenGitHub/dhscanner.service.kbgen/blob/main/.github/workflows/build.yml) and [queryengine](https://github.com/OrenGitHub/dhscanner.service.queryengine/blob/main/.github/workflows/build.yaml) ).

<a id="note-2"></a><sup>2</sup> Don't like to run binaries you didn't build yourself ? We like you already ! Build them [from source](#build-from-source--safest-cross-platform-)
