# Server resources: find what is using the CPU, then fix it

**Servers → open a server → Resources → Analyse usage.** It reads, over SSH and without changing anything, what the Docker containers and the server's own processes are using right now, and explains it.

## What you see

- **Recommendations**, most important first, each backed by a measured number: crash-looping containers, one application taking most of the CPU, containers together using most of the cores, a busy process outside Docker, a full disk or memory, and whether the load is only a short spike (builds, backups, migrations and the first minutes after a reboot cause spikes; measure again before changing anything).
- **By application**: CPU in cores (1.0 is one full core), memory, number of containers and any that keep restarting.
- **Busiest containers** and **busiest processes on the server**. Processes are sampled over one second, so they show the CPU being used now, not an average over the process's lifetime.
- **Docker disk use** and how much of it can be freed.

## Resource profiles (per application)

**Applications → open an application → Maintenance → Resource profile.** System Managers only. Applying a profile edits only the application's compose file in place (image, volumes, passwords and data are untouched), checks it, and recreates the containers whose settings changed. The database restarts for a few seconds. If the check fails the previous file is restored.

| Profile | What it does |
| --- | --- |
| Standard | The stack as shipped. Same as before profiles existed. |
| Light | Web requests and the database get CPU priority over background jobs (relative `cpu_shares`), and two web threads instead of four. Nothing is capped, so idle CPU is still usable. Use it when a busy queue slows the site or its neighbours down. |
| Minimal | Light plus hard CPU and memory limits per container and one web worker. A site can never use more than its share, but it is slower under load, and a worker that goes past its memory cap is restarted. Use it for small sites on a shared server. |

A profile is kept through upgrades, rollbacks and redeploys. Choosing Standard removes every setting the profile added.

What a profile cannot do: it shares the CPU more fairly, it does not make work disappear. If the analysis shows a container crash-looping, a stuck job or a process outside Docker, fix that first.

## Free up disk space

In the same card (System Managers only), choose what to clean:

- unused untagged Docker images;
- unused Docker images older than 7 days. This is where old tagged builds are cleared. An image is kept if any container (running or stopped) uses it, if a site uses it (including its custom and previous custom image), if a recent upgrade or rollback refers to it, or if it is the default image of a version. Docker itself also refuses to remove an image in use;
- Docker build cache older than 3 days;
- container logs over 50 MB (the logs are emptied, the containers are not touched);
- the system journal beyond 7 days;
- downloaded package files.

Running containers, volumes, databases and backups are never touched. The result shows how much was freed.

## Limits

The CPU figures are a snapshot, so a short spike can be missed or caught; the analysis says when the load looks like a spike. The profile edit, the limits taking effect (checked with `docker inspect`), the byte-for-byte return to Standard, the usage collector and the cleanup were tested on a Docker host; the effect of a profile on a loaded production server depends on the workload.
