# Container host setup — owner only

Licence posture: **personal use**, Docker Desktop free personal tier (D1, 2026-12-01).
[Docker subscription terms](https://www.docker.com/legal/docker-subscription-service-agreement/)
and [Desktop licensing](https://docs.docker.com/subscription/desktop-license/).
Recheck eligibility if use changes. No worker may accept terms or install software for the owner.

## Air: stage 0

1. On the Air, download the signed **Mac — Apple silicon** DMG from
   [Docker Desktop for Mac](https://docs.docker.com/desktop/setup/install/mac-install/)
   ([direct Apple silicon download](https://desktop.docker.com/mac/main/arm64/Docker.dmg)).
   Open the DMG and drag Docker to **Applications**. Let macOS verify the signed/notarized app;
   do not bypass Gatekeeper.
2. Launch Docker from Applications. **OWNER ONLY:** read and accept the Docker
   Subscription Service Agreement for personal use. Supply the owner's admin password
   when macOS asks to install the privileged helper. **Skip sign-in**.
3. Settings → General: **Start Docker Desktop when you sign in** on.
   Software updates: **Automatically check for updates** off. Choose **Apple
   Virtualization framework** and **VirtioFS** (version-dependent placement may be
   under Virtual Machine Options). Do not enable Docker VMM instead.
4. Settings → Resources: **CPUs 8; Memory 8 GB; Swap 1 GB; disk limit 64 GB**.
   File sharing must include **/Users/4list**. Apply and restart.
   D5's 16-GiB Air memory split: host reserve **8 GiB**. CPUs: all 8 cores
   (owner decision 2026-12-03, replacing the 7 vCPU plan).
   Only after the separate provider bridge-pool cap is installed and measured may
   the owner reduce reserve to 6 GiB and increase the VM to 10 GiB.
5. Keep the login session and Docker app running. From another machine's ssh session:

   ```sh
   ssh air 'PATH=$HOME/.docker/bin:/usr/local/bin:$PATH docker version'
   ssh air 'PATH=$HOME/.docker/bin:/usr/local/bin:$PATH docker run --rm debian:12-slim uname -r'
   ssh air 'PATH=$HOME/.docker/bin:/usr/local/bin:$PATH docker ps -a --filter label=cortados.task -q'
   ```

   Stage 0 acceptance: version prints **client and server**, uname prints the Linux VM
   kernel, and the last command prints **nothing**. Record Docker Desktop and server versions.
   A socket error is BLOCKED, not success; confirm Docker is running in the login session.
   Do not expose the unauthenticated Docker TCP socket or mount it in task containers.

Then follow [the spike report](CONTAINER-SPIKE-REPORT.md). This installation is a
prerequisite only: it does not enable container routing or grant any credential access.

## Studio — later, not authorized by this runbook

After the Air trial and owner authorization: use **Colima**, not Desktop (headless host).
32 GiB / 10 CPUs; VM **4 GiB / 2 vCPU**, `max_containers=2` after the trial.
The planned owner-managed configuration is
`colima start --cpu 2 --memory 4 --vm-type vz --mount-type virtiofs`;
install Lima/Colima/docker CLI and configure its launch service only in a separately
approved setup task. No installations were performed for stage 1.

## Pro — measure first

Run `python3 -B scripts/host_capacity_measure.py` on the Pro first.
Default `max_containers=1`, allowed range **1–2** only after measuring host headroom.
Do not copy the Air's VM budget onto the laptop. RSS suggestions are upper bounds,
not policy; account for models, interactive use and VM overhead before owner approval.
