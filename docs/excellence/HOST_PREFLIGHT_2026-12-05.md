# Read-only host preflight before diagnostic campaign

The founder has said they will confirm an exclusive quiet window; no confirmation has arrived. No load campaign or task-owned PostgreSQL start occurred in this excellence branch.

At the first read-only snapshot the root ext4 NVMe volume had about 16 GiB free, 19 GiB RAM available and roughly 61 MiB of 2 GiB swap free. Numerous unrelated containers, including other AgentFabric and Darshak services, were running and were left untouched. A later five-second sample found 14.27 GiB free, 19.37 GiB RAM available, no swap-in/out in that interval, about 15.51 MiB/s host disk writes and 1.65% aggregate CPU iowait. Four ten-second samples then found root free space 14.24 → 14.17 → 14.17 → 14.10 GiB, a 0.14 GiB decline over 30 seconds. Swap-in/out remained zero in that interval.

The prior physically durable 100K/40 run grew task-owned PostgreSQL data to about 1.6 GiB, with approximately 1.4 GiB additional physical files. At 14.10 GiB free, the stated 12 GiB stop threshold leaves only 2.10 GiB for the entire new database growth, diagnostic logs and unrelated writes. The short host write trend is not a reliable long-run forecast or an AgentFabric attribution, but it removes prudent margin. The mounted QNAP network share is not an authorized local durable PostgreSQL substitute and was not used.

**Gate: BLOCKED for sustained load on this host at this preflight.** Resume only after explicit exclusive-window confirmation and a stable, authorized local durable volume with at least 20 GiB free, or equivalent measured headroom under a revised documented safety budget. Recheck disk, swap activity and competing workloads immediately before any run. Do not delete unrelated files, disable durability or move PostgreSQL to temporary storage to manufacture a clean result.

## Subsequent authorized window

The founder later supplied a quiet window and increased local disk headroom. A fresh 60-second sample found 25.330–25.340 GiB free and at least 22.311 GiB available RAM; no meaningful swap paging occurred. The unchanged task-owned 100K/40 campaign then ran on physical NVMe with a 12-GiB disk stop guard, 8-GiB available-RAM guard and 8-GiB PostgreSQL-data guard. Its minimum sampled free disk was 23.177 GiB, so none of these guards fired. The complete result is **FAIL** for workload acceptance, not BLOCKED for space; see `SUSTAINED_100K40_2026-12-05.md`. This section preserves the earlier blocked preflight as historical evidence.
