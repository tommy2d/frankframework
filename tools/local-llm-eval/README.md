# Local LLM check for integration building

Answers one question: is a given model good and fast enough to build
Frank!Framework integrations? It sends seven tasks to any OpenAI-compatible
endpoint, validates every generated configuration against `FrankConfig.xsd`
and measures speed. It was written to try Qwen4-35B-A3B on a 16 GB GPU, but
it works for any model, including the one currently used through OpenRouter.

## What it tests

| Task | What it shows |
|---|---|
| `hello-api`, `rest-proxy`, `xml-transform`, `json-to-db`, `routing` | Can the model write a valid adapter from a description? |
| `fix-broken` | Can it repair a configuration with invented elements and attributes? |
| `tool-call` | Does it emit a well-formed tool call (needed for agent-style use)? |

A configuration passes when it is well-formed, valid against the schema,
contains the expected elements, and every `<Forward>` points to an existing
pipe or exit. When it fails, the errors are sent back to the model up to
two times, so the result separates "correct on first try" from "correct
after repair".

The checks do not prove that the adapter behaves correctly at runtime. Read
the generated files in `results/<label>/` before drawing conclusions.

## Requirements

- Python 3.9 or newer. No packages are required.
- Recommended: `pip install lxml`. Without it only element names are
  checked, not attributes or nesting.
- The schema `FrankConfig.xsd`. It is read from this folder when present
  (the zip distribution includes it), otherwise from
  `core/src/main/resources/xml/xsd/` in the repository. Or pass `--xsd`.

Check the installation without a model:

    python llm_eval.py --self-test

## 1. Start the model locally

Use the llama.cpp server; it lets you decide what goes on the GPU. Download
a recent release from https://github.com/ggml-org/llama.cpp/releases (the
CUDA build for an NVIDIA card). A starting point for 16 GB VRAM and 32 GB RAM:

    llama-server -hf unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M --jinja -c 32768 -ngl 99 --n-cpu-moe 20 --port 8080

- The first start downloads roughly 20 GB.
- `--n-cpu-moe` is the number of layers whose expert weights stay in system
  RAM. Lower it until VRAM is nearly full (watch `nvidia-smi`); raise it if
  the server runs out of memory. Lower is faster.
- `--jinja` is needed for the tool-call task.
- `-c` is the context size. Larger costs VRAM.

These flags were not tried on real hardware. The model is new, so follow
https://unsloth.ai/docs/models/qwen4 if the command is rejected, and use
the sampling settings recommended there.

## 2. Run the check

    python llm_eval.py --label qwen4-q4

Results are printed and saved in `results/qwen4-q4/`, including every raw
reply and every generated configuration.

Useful options:

- `--base-url http://localhost:11434/v1 --model <name>` for Ollama.
- `--only routing,fix-broken` to run some tasks.
- `--system-prompt <file>` to use the real ViscoFoundry prompt instead of
  the bundled `system-prompt.md`. This makes the result much more
  representative.
- `--repair-rounds 0` to measure first-try quality only.

## 3. Compare with the model you use today

Run the same tasks through OpenRouter, then compare:

    set OPENROUTER_API_KEY=...          (Linux/macOS: export OPENROUTER_API_KEY=...)
    python llm_eval.py --base-url https://openrouter.ai/api/v1 --api-key-env OPENROUTER_API_KEY --model <current-model-id> --label current
    python llm_eval.py --compare results/current results/qwen4-q4

To compare quantisations, start the server with another build (for example
`UD-Q3_K_XL`) and run again with another `--label`.

## Reading the result

- **Correct on first try** is the main quality signal. A model that needs
  the repair loop for most tasks will be slow and fragile in practice.
- **Tokens per second** decides whether it is pleasant to work with. As a
  rule of thumb, an adapter is 300 to 800 tokens, and a thinking model
  spends more on reasoning first: below about 10 tokens/s each answer takes
  minutes.
- Seven tasks is a smoke test, not a benchmark. Add your own real
  integration requests to `tasks.json`; a reference solution in
  `reference/<id>.xml` is optional and only used by `--self-test`.
