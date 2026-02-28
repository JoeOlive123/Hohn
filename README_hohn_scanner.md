# Hohn Protocol v3.0 — Setup & Usage

## Quick Start

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Set your API key
export ANTHROPIC_API_KEY="sk-ant-..."

# 3. Run
python hohn_scanner.py --candidates 50 --batch 5
```

## CLI Options

| Flag | Default | Description |
|------|---------|-------------|
| `--candidates` | 50 | Max companies from FMP pre-screen |
| `--batch` | 5 | Parallel batch size (1 = sequential) |
| `--resume` | off | Skip already-analyzed tickers |
| `--no-extended-thinking` | off | Disable extended thinking (faster) |
| `--output-dir` | `hohn_results/` | Output directory |

## Examples

```bash
# Test run — 20 companies, one at a time
python hohn_scanner.py --candidates 20 --batch 1

# Full scan — 500 companies, 20 parallel
python hohn_scanner.py --candidates 500 --batch 20

# Resume interrupted scan
python hohn_scanner.py --candidates 500 --batch 20 --resume

# Fast mode — no extended thinking
python hohn_scanner.py --candidates 100 --batch 10 --no-extended-thinking
```

## Output Files

All saved to `./hohn_results/`:

- **all_results.json** — Full analysis data for every company
- **strong_buys.json** — Only STRONG BUY + BUY rated companies
- **results_summary.csv** — Spreadsheet-ready summary (open in Excel)
- **.progress.json** — Resume state (used by --resume flag)

## Cost Estimate (Opus 4.6)

| Candidates | Extended Thinking | Est. Cost | Est. Time (batch 5) |
|-----------|------------------|-----------|---------------------|
| 50 | ON | ~$5-10 | ~20-30 min |
| 100 | ON | ~$10-20 | ~40-60 min |
| 500 | ON | ~$50-100 | ~3-5 hrs |
| 500 | OFF | ~$30-60 | ~2-3 hrs |

## Notes

- Results save progressively — if interrupted, use `--resume` to continue
- Batch size 5-10 is the sweet spot for speed vs rate limits
- Extended thinking improves verdict quality, especially for borderline cases
- The FMP API key included is rate-limited; for heavy usage get your own at financialmodelingprep.com
