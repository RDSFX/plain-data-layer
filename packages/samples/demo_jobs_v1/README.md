# Flow Package: demo_jobs (v1)

- Domain: `recruitment`
- Target version: `1`
- Required capabilities: `['http']`

## Standalone Usage

```bash
./bin/flow run --config config/local.example.json --output ./runs
./bin/flow replay --input ./runs/<run_id> --output ./checks
```

Exit codes: `0` allow, `2` quality/assertion failed, `3` execution failed.
