# sq: a slurm-like queue for one shared node

```
sq gpu -- python train.py              # use the GPU, alongside other non-perf jobs
sq gpu perf -- ./bench                 # exclusive use of the GPU
sq gpu cpu perf -- ./bench             # exclusive use of the GPU and the CPU
sq cpu perf -- make -j16 bench         # exclusive use of the CPU
sq -b gpu -- python train.py           # background: print the job id, log to a file
```

There is one queue for all users. A root daemon (`sqd`) owns it, and every user
talks to it with the `sq` command.

## Running a job is like running the command yourself

Your job runs with your uid, gid and supplementary groups, as reported by the
kernel for the calling process. It runs in your current directory and gets your
environment, umask and resource limits (`ulimit`).

By default `sq` waits in the foreground. While the job runs, `sq` passes it your
terminal's stdin, stdout and stderr, forwards Ctrl-C, Ctrl-\ and Ctrl-Z to it,
and exits with the job's exit status. Pipes and redirections work as usual
(`echo x | sq cpu -- cat > out`). If `sq` itself is killed, the job is
cancelled. The one difference is that the job has no controlling terminal, so
programs that open `/dev/tty` directly (password prompts, `less`) won't work.

With `-b` the job runs in the background instead. stdin is `/dev/null`, output
goes to `/var/lib/sq/logs/<id>.log` (readable only by you) or to the file given
with `-o FILE`, and the job keeps running after you log out.

```
sq ls [-a]          the queue (-a: include finished jobs)
sq log [-f] ID      a job's log (-f: follow)
sq wait ID...       wait; exit with the first failure's status
sq cancel ID... | -a
sq info ID...       details (directory and output are shown only to the owner)
sq quota            every user's quota balance
sq shame [-n N]     the pillar of shame
sq blame [clear]    what disturbed your perf jobs (clear: dismiss the list)
sq clean            forget your finished jobs and delete their logs
```

## Who waits for whom

Each job claims `gpu`, `cpu` or both. The default is `cpu`. `perf` makes the
claimed resources exclusive. **Only perf jobs block anything:**

| running \ new job | `gpu` | `cpu` | `gpu perf` | `cpu perf` | `gpu cpu perf` |
|---|---|---|---|---|---|
| `gpu`             | runs  | runs  | waits      | runs       | waits |
| `cpu`             | runs  | runs  | runs       | waits      | waits |
| `gpu perf`        | waits | runs  | waits      | runs       | waits |
| `cpu perf`        | runs  | waits | runs       | waits      | waits |
| `gpu cpu perf`    | waits | waits | waits      | waits      | waits |

## Which job goes next (quota)

Every user has a quota balance, measured in hours.

1. Go through the queue in submission order and pick the first job whose user's
   quota is **above 1h**. If no job qualifies, add 1h to every user and go
   through the queue again.
2. If the picked job conflicts with nothing running and with no job picked
   before it, it starts. Otherwise it waits, and its claim also keeps out later
   jobs that conflict with it. So a perf job waiting for the GPU is not starved
   by a stream of `gpu` jobs. Jobs that don't conflict with it still start
   (backfill).
3. Repeat until every queued job has been picked.

Running jobs use up quota. For each resource, every second is **split evenly
across the users using it**. Two users sharing the GPU each pay 0.5s per second.
A user's second shared job costs nothing extra. A `gpu cpu perf` job pays for
both resources. Balances are capped at 24h, so idle users stop accumulating
quota. A new user starts with the balance an idle user would have. All of these
numbers can be changed in `/etc/sq.conf`.

## The pillar of shame

While a perf job runs, `sqd` checks every 10s for heavy processes that were
**not** submitted through sq:

- During a `cpu perf` job: any process group using at least 1 CPU core.
- During a `gpu perf` job: any process using at least 10% of the GPU's SMs in
  two samples in a row (measured with `nvidia-smi pmon`).

Processes inside sq jobs are never flagged. Neither are those of root and
system users (uid < 1000). For each offender, `sqd`:

- writes an alert into the perf job's log (or onto its terminal, for a
  foreground job) and into `/var/log/sq/alerts.log`;
- appends the user, pid, usage, disturbed job and command to
  `/var/log/sq/pillarofshame.log`. The file is owned by root, so users can read
  it (`sq shame`) but cannot change it;
- records the disturbance on the perf job itself. `sq ls -a` and `sq wait` mark
  the job `disturbed`, `sq info` lists each disturbance, and a foreground job
  tells you when it ends.

`sq blame` shows the owner of a perf job what disturbed it: when it happened,
the resource and usage, and the offending user, pid and exact command.
`sq blame clear` dismisses that list. The job's own record and the pillar of
shame are kept.

## Install / update / remove

```
sudo ./install.sh                    # installs /usr/local/bin/sq, sqd.service, /etc/sq.conf
systemctl status sqd; journalctl -u sqd
sudo systemctl restart sqd           # after an update (cancels running jobs; queued -b jobs are kept)
sudo systemctl disable --now sqd && sudo rm /usr/local/bin/sq /etc/systemd/system/sqd.service
```

Requires Linux 5.3+, Python 3.9+ and systemd. State lives in `/var/lib/sq`
(`queue.db`, root-only; `logs/`), and logs in `/var/log/sq`.

## Tests

```
python3 -m unittest discover -s tests -v
```

The end-to-end tests run an unprivileged daemon in a temporary directory. You
can do the same by hand with `SQ_SOCKET`, `SQ_STATE_DIR`, `SQ_LOG_DIR` and
`SQ_CONFIG`. An unprivileged daemon only accepts its own user's jobs.
