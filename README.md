# skills

A collection of agent skills.

Each non-hidden top-level directory is a skill, named after its directory. A skill follows the standard Agent Skills layout: `SKILL.md` at the root, with optional `scripts/`, `references/`, and `assets/` directories.

## skills.sh

`skills.sh` lists the skills in the remote repository and pulls them into a local directory. It needs `git`.

```bash
./skills.sh list
./skills.sh pull <name>... [--output DIR]
./skills.sh pull --all [--output DIR]
```

The script is self-contained, so it can also be run directly from the remote repository:

```bash
curl -fsSL https://raw.githubusercontent.com/eidnoat/skills/main/skills.sh | bash -s -- list
```

Run `./skills.sh --help` for all options and details.
