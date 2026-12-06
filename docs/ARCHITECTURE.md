# CTF Discord Tidy Bot architecture

## System Overview

The workstation reads numbered competition folders in the challenge archive starting at 4-bi0sCTF. The watcher waits for completed records and updates challenge threads in the corresponding Discord channel. Optional Git synchronization shares catalog metadata.

## Trust & Data Boundaries

The Discord token remains in local environment configuration. Normal Git synchronization shares the catalog metadata described in the README. Local prompts and handouts are distributed through configured Discord workflows.
