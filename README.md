# Colab Runner

## Installation

```bash
uv add "colab-runner @ git+https://github.com/zebra314/colab-runner.git"
```

To update:

```bash
uv sync -P colab-runner
```

## Configuration

Create `colab.toml` in project root:

```toml
session = "my-exp"
gpu = "A100"
timeout = 72000
retry = 60
include = ["data", "src"]
outputs = ["results", "checkpoints"]
sequence = [
    ["scripts/train_a.py", "scripts/train_b.py"],
    ["scripts/evaluate.py"],
]
```

## Usage

```bash
# Check status & usage
uv run colab-runner check

# Run experiments
uv run colab-runner run
uv run colab-runner run --dry-run
uv run colab-runner run -c configs/exp_a.toml

# Manage session (supports -c)
uv run colab-runner start
uv run colab-runner ssh
uv run colab-runner stop
```

## Optional

Override config (e.g. `configs/exp_a.toml`, inherits defaults from `colab.toml`):

```toml
session = "my-exp-a"
sequence = [["scripts/train_a.py"]]
```

Discord notifications (`.env` in project root):

```dotenv
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
```
