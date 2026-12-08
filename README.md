# KeenInsight

This repository contains several generations of the KeenInsight research and
demo work. The branches are intentionally separated by use case; the `main`
branch is the repository landing page, while the runnable implementations live
on the branches below.

## Which branch should I use?

| Goal | Branch | Contents | Entry point |
| --- | --- | --- | --- |
| Run the current KeenInsight demo | `v2-demo-stack` | MySQL and PostgreSQL demo stacks, bilingual portal, SysInsight/DREAM bridge, tuning lab, SHAP model, Prometheus rules and Grafana dashboards | `bash scripts/deploy.sh install` |
| Run the PostgreSQL evidence-first control plane | `v2-control-plane` | PostgreSQL control plane with Docker Compose, eBPF/BCC collection, event pipeline, probe adaptation, diagnosis, RAG and tuning workflows | `docker compose up --build` |
| Reproduce the eBPF paper experiments | `experiment/ebpf-paper-20261103` | Bounded eBPF collection, six-case TPS comparison, hybrid diagnosis and tuning pipeline | See the branch README |
| Read the replay/thesis material | `db-replay` | Replay evaluation design, thesis chapters and supporting documentation | See the branch documentation |
| Inspect the original Vue/Python/C++ reference | `main` | Historical frontend/backend/C++ layout and project landing page | Reference only |

## v2-demo-stack

This is the current runnable demo stack described in most of the project
documentation.

It contains:

- `monitoring/` - Prometheus, node_exporter, postgres_exporter and Grafana OSS
  configuration, alert rules and dashboards;
- `perf-anomaly-demo/` - the SysInsight/DREAM bridge, read-only portal API,
  English and Chinese portal pages, MySQL and PostgreSQL tuning labs, SHAP
  model artifacts and function/source evidence;
- `sysinsight-tuning-demo/` - isolated single-step tuning replay;
- deployment, validation and test scripts under `scripts/` and
  `perf-anomaly-demo/`.

Typical local entry points after deployment:

| Service | PostgreSQL | MySQL |
| --- | --- | --- |
| English portal | `http://127.0.0.1:8001/keeninsight/` | `http://127.0.0.1:8006/keeninsight/` |
| Chinese portal | `http://127.0.0.1:8004/keeninsight/` | `http://127.0.0.1:8007/keeninsight/` |
| Experiment lab | `http://127.0.0.1:8001/lab` | `http://127.0.0.1:8006/lab` |
| Grafana | `http://127.0.0.1:8002/` | `http://127.0.0.1:8002/` |
| Prometheus | `http://127.0.0.1:8003/` | `http://127.0.0.1:8003/` |

The full deployment, configuration, data-preparation and experiment
instructions are in the branch README:
<https://github.com/Avalephh/KeenInsight/blob/v2-demo-stack/README.md>.

## v2-control-plane

This branch implements a PostgreSQL-focused, evidence-first control plane. It
contains a Dockerized application under `app/`, a console and legacy-compatible
page set, a background collector, eBPF/BCC monitoring, an event pipeline with a
PostgreSQL outbox, probe adaptation, model-assisted diagnosis, source/LLVM
analysis, RAG retrieval and typed tuning workflows.

Quick start:

```bash
git checkout v2-control-plane
docker compose up --build
```

Then open <http://localhost:8000> for the demo shell and
<http://localhost:8000/console> for the control plane.

The implementation, measurement and audit notes are in the branch README and
`docs/` directory:
<https://github.com/Avalephh/KeenInsight/tree/v2-control-plane>.

## Other branches

- `experiment/ebpf-paper-20261103` contains the eBPF collection and six-case
  paper experiment pipeline.
- `db-replay` contains the replay/thesis documentation and supporting files.
- Retired branches are preserved as Git tags under `archive/*`. List them with:

```bash
git tag -l 'archive/*'
```

## Start from a clean checkout

```bash
git clone https://github.com/Avalephh/KeenInsight.git
cd KeenInsight
git branch -a
```

Choose the branch that matches your task, then follow its README. The
`v2-demo-stack` and `v2-control-plane` branches are independent runnable
stacks; do not mix their deployment instructions.
