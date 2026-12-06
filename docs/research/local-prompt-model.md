# Local prompt model: investigation (2026-12-06)

**Question:** can a local vision-language model replace the Claude CLI calls that write the three SA3 prompts, at Sonnet's quality and at least its speed?

**Answer:** not yet. We kept Claude Sonnet. Nothing in the app changed.

## Setup

- Apple M5, 24 GB. mlx-vlm 0.8.3 on mlx 0.32.5. Each model was loaded once and warmed up.
- 6 example photos (3 iPhone, 3 USB camera), 30 s clips, the app's own system prompts and validation.
- All three modes were generated in one batch (`batch_generate`), with the image's long edge at 896 px.
- Prompting would run before rendering, so prompting and rendering never share the GPU. Both models would stay loaded, so they do share memory.
- Quality was scored 1–5 per photo × mode by a blind judge (Claude, labels shuffled) against `bridge/prompts/*.md`.
- The bench, results and scores live outside this repo, in `../local-llm/`.

## Results

| Model (4-bit MLX) | All three prompts ready (median) | Valid on first try | Quality (1–5) | Peak memory |
|---|---|---|---|---|
| Claude Sonnet (app today) | 2.8 s | 18/18 | 5.0 | none (runs remotely) |
| Gemma 4 E4B-it | 6.4 s | 18/18 | 3.1 | 6.7 GB |
| Qwen3.5-9B | 23.9 s | 13/18 | 3.1 | 7.8 GB |
| Qwen3.5-4B | 15.7 s | 4/18 | 2.4 | 4.9 GB |

- **Speed:** Gemma spends about 2.8 s reading the photo and prompts (about 3.3k tokens) and about 3.4 s writing (about 270 tokens at 79 tok/s). A shorter system prompt or fewer output tokens might save 1–2 s (untested). Shrinking the image barely helps.
- **Quality:** Sonnet scored highest in every photo × mode.
  - **Gemma:** consistent but generic: few concrete events, thin instrumentation, rarely turns colours into timbre.
  - **Qwen 9B:** pastes descriptor phrases in verbatim.
  - **Qwen 4B:** leaks location labels, copies the system prompt's example, and often drops the JSON wrapper.
- **Caveat:** a Claude judge may favour Sonnet's style, but the gap is far larger than that bias.

## If revisited

Gemma 4 E4B (`mlx-community/gemma-4-e4b-it-4bit`) is the candidate to use as an **offline fallback** if a Claude call fails (venue wifi), not as a replacement: about 6 s of prompting, weaker but valid prompts, and 6.7 GB alongside SA3.
