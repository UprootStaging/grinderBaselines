# grinderBaselines
Baselines for grinder runs

## Pass Rate Chart

`scripts/prepareChart.py` generates an SVG chart plotting the pass rate (%) of `gngr/results.json` across its git commit history, along with a horizontal reference line for the latest `firefox/results.json` pass rate (labeled `firefox <year>` using its commit year).

### Requirements

- Python 3 (standard library only; no external dependencies)
- `git`

### Usage

Run from the repository root to generate `chart.svg`:

```bash
python3 scripts/prepareChart.py
```

By default, gaps in commit history longer than 90 days are compacted with axis break markers so active periods remain readable. You can adjust the gap threshold with `--max-gap-days`, display gap duration labels with `--show-gap-labels`, or switch to a strictly linear time axis with `--linear`:

```bash
python3 scripts/prepareChart.py -o pass-rate.svg --y-min 20 --y-max 90
python3 scripts/prepareChart.py --max-gap-days 30
python3 scripts/prepareChart.py --linear
```

See all available options:

```bash
python3 scripts/prepareChart.py --help
```

Open the generated `.svg` file in any web browser or SVG viewer.

