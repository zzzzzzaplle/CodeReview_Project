---
description: Review current Git changes, generate a concise commit
  message, then automatically stage all changes, commit, and push. Use
  when the user asks to commit, save, or push their current changes.
name: git-auto-commit-push
---

# Git Auto Commit & Push

Automatically review the current repository changes and complete
`git add .`, `git commit`, and `git push`.

## Workflow

1.  **Check the repository**
    -   Run `git status --short --branch`.
    -   If there are no changes to commit, report that and stop.
    -   Inspect `git diff` and `git diff --cached` to understand
        tracked-file changes.
    -   Note untracked files from `git status`; inspect relevant files
        when needed to understand what will be committed.
2.  **Stage all changes**
    -   Run `git add .`.
    -   Run `git diff --cached` and `git status --short` to review
        exactly what is staged.
    -   Do not stage files outside the current repository.
3.  **Generate the commit message**
    -   Base it on the staged changes, not on assumptions.
    -   Keep it concise and specific.
    -   Follow the repository's recent commit-message style when clear;
        otherwise use a simple Conventional Commit format, such as
        `feat: add ...`, `fix: handle ...`, or `docs: update ...`.
4.  **Commit**
    -   Run `git commit -m "<message>"`.
    -   Do not amend or rewrite an existing commit.
5.  **Push**
    -   After a successful commit, run `git push`.
    -   If the current branch has no upstream, and an `origin` remote
        exists, run `git push -u origin HEAD`.
    -   Never use `--force` or `--force-with-lease`.
6.  **Report**
    -   Report the commit message, short commit hash, branch, and push
        result.
    -   If any step fails, stop and explain the error. Do not claim that
        the commit or push succeeded unless the command confirms it.

## Stop conditions

-   If there are no changes, stop without creating an empty commit.
-   If the staged changes visibly contain credentials, access tokens,
    private keys, or other secrets, stop and identify the suspected
    file(s); do not commit or push them.
-   If `git add`, `git commit`, or `git push` fails, stop and report the
    failure. Do not bypass hooks, change Git configuration, or
    force-push.
-   Do not modify application source files as part of this workflow.

## Execution policy

When the user invokes this skill to commit or push, execute the workflow
directly without asking for confirmation. Do not push unless the commit
succeeds.
