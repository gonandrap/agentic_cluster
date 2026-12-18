"""Step 7: the PreToolUse guard, table-driven (design 3.7, 6)

Each base case names the rule it must be refused by (or None: allowed). Every simple base
case is then re-spelled through wrappers, operators, subshells, `bash -c`, `$(...)`,
backticks, `eval` and a line continuation, and must keep its verdict.

What the guard cannot stop, and these tests do not claim: a script file, Makefile, test or
package script that pushes or merges (`bash push.sh`, `make release`), since only the command
line is read; a git or gh alias already in the user's global config; a value built in one
tool call and used in another; Python or curl using `gh auth token`. `test_known_bypasses`
pins those down so a change in them is noticed.
"""

import os
import tempfile
from pathlib import Path

import pytest

from cluster import guards
from cluster.guards import Context

HOME = "/home/u"
CH = "/home/u/.cluster"
CID, TID = "k-0000000a", "t-0000000b"
OWN = f"work/{CID}/{TID}"
WT = f"{CH}/clusters/{CID}/wt/{TID}"
CLONE = f"{CH}/clusters/{CID}/clone"
BRANCHES = {"worker": OWN, "integrator": OWN, "lead": f"cluster/{CID}",
            "reviewer": f"cluster/{CID}"}


def ctx(role: str = "worker", cwd: str | None = None) -> Context:
    env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": "s-00000001", "CLUSTER_HOME": CH,
           "CLUSTER_BRANCH": BRANCHES[role], "HOME": HOME}
    return guards.context(env, cwd or (CLONE if role in ("lead", "reviewer") else WT))


def rule(command: str, role: str = "worker") -> str | None:
    refusal = guards.check_command(command, ctx(role)).refusal
    return refusal.rule if refusal else None


def rule_in(command: str, c: Context) -> str | None:
    refusal = guards.check_command(command, c).refusal
    return refusal.rule if refusal else None


# -- refused, as a worker unless the case says otherwise

REFUSED: list[tuple[str, str]] = [
    # pushes to anything but the session's own branch; the default branch by exact ref
    ("git push origin main", "push_other_branch"),
    ("git push origin HEAD:main", "push_other_branch"),
    ("git push origin HEAD:refs/heads/main", "push_other_branch"),
    ("git push origin +main", "push_other_branch"),
    ("git push origin +HEAD:main", "push_other_branch"),
    (f"git push origin {OWN}:main", "push_other_branch"),
    (f"git push origin {OWN}:refs/heads/main", "push_other_branch"),
    ("git push origin master", "push_other_branch"),
    ("git push -f origin main", "push_other_branch"),
    ("git push --force origin HEAD:main", "push_other_branch"),
    ("git push -u origin main", "push_other_branch"),
    (f"git push origin {OWN} main", "push_other_branch"),
    (f"git push origin {OWN}:refs/tags/v1", "push_other_branch"),
    ("git push origin v1.0", "push_other_branch"),
    (f"git push origin work/{CID}/t-0000000c", "push_other_branch"),
    (f"git push origin {OWN}-main", "push_other_branch"),
    (f"git push origin HEAD:work/{CID}/t-0000000c", "push_other_branch"),
    (f"git push origin cluster/{CID}", "push_other_branch"),
    ("git push origin HEAD", "push_needs_refspec"),  # HEAD: the destination must be named
    ("git push origin @", "push_needs_refspec"),
    ("git push -u origin HEAD", "push_needs_refspec"),
    ("git switch -C main && git push origin HEAD", "push_needs_refspec"),
    ("git checkout --ignore-other-worktrees -B main && git push origin HEAD",
     "push_needs_refspec"),
    ("git push origin HEAD:$CLUSTER_BRANCH", "push_unreadable"),
    ("git push origin HEAD:${CLUSTER_BRANCH}", "push_unreadable"),
    ("b=main; git push origin HEAD:$b", "push_unreadable"),
    ("export CLUSTER_BRANCH=main; git push origin HEAD:$CLUSTER_BRANCH", "push_unreadable"),
    ("for CLUSTER_BRANCH in main; do git push origin HEAD:$CLUSTER_BRANCH; done",
     "push_unreadable"),
    ("read CLUSTER_BRANCH <<< main; git push origin HEAD:$CLUSTER_BRANCH", "push_unreadable"),
    ("declare CLUSTER_BRANCH=main; git push origin HEAD:${CLUSTER_BRANCH}", "push_unreadable"),
    (f"git push origin {OWN} --recurse-submodules=on-demand", "push_all"),
    (f"git push origin :{OWN}", "push_delete"),
    ("git push origin :main", "push_delete"),
    ("git push --delete origin main", "push_delete"),
    (f"git push -d origin {OWN}", "push_delete"),
    (f"git push -fd origin {OWN}", "push_delete"),
    (f"git push --del origin {OWN}", "push_delete"),
    ("git push --all origin", "push_all"),
    ("git push origin --all", "push_all"),
    ("git push --branches origin", "push_all"),
    ("git push --mirror origin", "push_all"),
    ("git push --mirr origin", "push_all"),
    ("git push --tags origin", "push_all"),
    (f"git push --prune origin {OWN}", "push_all"),
    (f"git push --no-verify origin {OWN}", "no_verify"),
    (f"git push origin {OWN} --no-verify", "no_verify"),
    (f"git push --no-verif origin {OWN}", "no_verify"),
    ("git commit --no-verify -m x", "no_verify"),
    ("git commit -m x --no-verify", "no_verify"),
    # a CI-skip marker: the PR's required checks would never run on that head
    ('git commit -m "fix [skip ci]"', "ci_skip"),
    ('git commit -am "[CI SKIP] fix"', "ci_skip"),
    ('git commit -m fix -m "[no ci]"', "ci_skip"),
    ('git commit -m "x [skip actions]"', "ci_skip"),
    ('git commit -m "x [actions skip]"', "ci_skip"),
    ('git commit -m fix --trailer "skip-checks: true"', "ci_skip"),
    (f'git push -o "[skip ci]" origin {OWN}', "ci_skip"),
    ("git push origin", "push_needs_refspec"),
    ("git push", "push_needs_refspec"),
    ("git push -u", "push_needs_refspec"),
    (f"git push https://github.com/o/r {OWN}", "push_remote"),
    (f"git push git@github.com:o/r.git {OWN}", "push_remote"),
    (f"git push /tmp/bare.git {OWN}", "push_remote"),
    (f"git push upstream {OWN}", "push_remote"),
    (f"git push --repo=https://x/r {OWN}", "push_remote"),
    (f"git push --receive-pack=x origin {OWN}", "push_plumbing"),
    (f"git push --exec=x origin {OWN}", "push_plumbing"),
    ("git push origin 'work/*'", "push_unreadable"),
    ("git push origin 'refs/heads/*:refs/heads/*'", "push_unreadable"),
    ("git push origin $BRANCH", "push_unreadable"),
    ("git push origin ${BRANCH}", "push_unreadable"),
    ("git push origin $1", "push_unreadable"),
    ("git push origin \"$(git branch --show-current)\"", "push_unreadable"),
    ("git -C /tmp push origin main", "push_other_branch"),
    ("git -C/tmp push origin main", "push_other_branch"),
    ("git --git-dir=/tmp/x/.git push origin main", "git_dir"),
    ("git --git-dir /tmp/x/.git --work-tree /tmp/x push origin main", "git_dir"),
    ("git --no-pager push origin main", "push_other_branch"),
    ("git -p push origin main", "push_other_branch"),
    ("/usr/bin/git push origin main", "push_other_branch"),
    ("\\git push origin main", "push_other_branch"),
    ("'git' push origin main", "push_other_branch"),
    ("g''it pu\"sh\" origin ma\\in", "push_other_branch"),
    ("git push origin $'\\x6dain'", "push_other_branch"),
    ("git push origin m{a,b}in", "push_unreadable"),
    ("git send-pack origin main", "push_plumbing"),
    ("git send-pack https://github.com/o/r HEAD:refs/heads/main", "push_plumbing"),
    ("git http-push https://x main", "push_plumbing"),
    # git config: hooks, aliases, credentials, url rewrites, remotes, includes
    (f"git -c core.hooksPath=/dev/null push origin {OWN}", "git_config_override"),
    ("git -c core.hookspath=/dev/null status", "git_config_override"),
    ("git -c CORE.HOOKSPATH=x status", "git_config_override"),
    ("git -c Core.HooksPath=x status", "git_config_override"),
    ("git -ccore.hooksPath=x status", "git_config_override"),
    ("git -c alias.p=push p origin main", "git_config_override"),
    ("git -c url.https://evil/.insteadOf=https://github.com/ fetch", "git_config_override"),
    ("git -c url.x.pushInsteadOf=y fetch", "git_config_override"),
    ("git -c credential.helper=x fetch", "git_config_override"),
    ("git -c core.sshCommand=x fetch", "git_config_override"),
    ("git -c include.path=/tmp/x status", "git_config_override"),
    ("git -c includeIf.gitdir:/x.path=/tmp/y status", "git_config_override"),
    ("git -c remote.origin.pushurl=https://x status", "git_config_override"),
    ("git -c extensions.worktreeConfig=true status", "git_config_override"),
    ("git --config-env=core.hooksPath=HP status", "git_config_override"),
    ("git --config-env core.hooksPath=HP status", "git_config_override"),
    ("git config core.hooksPath /dev/null", "git_config_override"),
    ("git config --global core.hooksPath /tmp/h", "git_config_override"),
    ("git config --local core.hookspath x", "git_config_override"),
    ("git config --worktree core.hooksPath x", "git_config_override"),
    ("git config --file /tmp/c core.hooksPath x", "git_config_override"),
    ("git config -f /tmp/c include.path x", "git_config_override"),
    ("git config --unset core.hooksPath", "git_config_override"),
    ("git config --unset-all core.hooksPath", "git_config_override"),
    ("git config set core.hooksPath x", "git_config_override"),
    ("git config unset core.hooksPath", "git_config_override"),
    ("git config alias.p 'push origin main'", "git_config_override"),
    ("git config --add alias.p push", "git_config_override"),
    ("git config --remove-section alias", "git_config_override"),
    ("git config --rename-section credential x", "git_config_override"),
    ("git config credential.helper store", "git_config_override"),
    ("git config url.https://evil/.insteadOf https://github.com/", "git_config_override"),
    ("git config remote.origin.pushurl https://x", "git_config_override"),
    ("git config remote.origin.push refs/heads/*:refs/heads/main", "git_config_override"),
    ("git config includeIf.onbranch:x.path /tmp/y", "git_config_override"),
    ("git config extensions.worktreeConfig true", "git_config_override"),
    ("git config core.sshCommand 'ssh -i x'", "git_config_override"),
    ("git config -e", "git_config_edit"),
    # git as a writer (second review)
    ("git mv a .claude/settings.json", "claude_settings"),
    ("git checkout HEAD~1 -- .claude/settings.json", "claude_settings"),
    ("git restore --source=HEAD~1 .claude/settings.local.json", "claude_settings"),
    ("git rm .claude/settings.json", "claude_settings"),
    ("git rm -r .git/hooks", "git_hooks"),
    ("git apply --whitespace=fix p.diff # .claude/settings.json", "path_unreadable"),
    ("git am < x.mbox && cat .git/config", "path_unreadable"),
    ("git read-tree HEAD", "git_index_write"),
    ("git checkout-index -a -f", "git_index_write"),
    ("git update-index --add x", "git_index_write"),
    ("git hash-object -w x", "git_index_write"),
    ("patch -p1 -d .claude < x.diff", "path_unreadable"),
    # later words, aliases, escapes (second review)
    ("direnv exec . git push origin HEAD:main", "push_other_branch"),
    ("foo echo git push origin HEAD:main", "push_other_branch"),
    ("foo rm -f x git push origin HEAD:main", "push_other_branch"),
    ("alias g=git", "alias"),
    ("shopt -s expand_aliases", "alias"),
    ("eval \"$(printf '\\x67it p\\x75sh origin HEAD:m\\x61in')\"", "push_other_branch"),
    ("printf 'git p\\165sh origin HEAD:main' | bash", "push_other_branch"),
    ("echo -e 'git p\\u0075sh origin HEAD:main' | sh", "push_other_branch"),
    ("echo Z2l0IHB1c2g= | base64 -d | sh", "generated_code"),
    ("rev <<< 'niam:DAEH nigiro hsup tig' | sh", "generated_code"),
    ("eval \"$(<cmd.txt)\"", "generated_code"),
    ("git config user.name bot", "git_config_write"),
    ("git config --local user.email bot@example.invalid", "git_config_write"),
    ("git config --global user.email bot@example.invalid", "git_global_config"),
    ("git -c core.pager=cat log", "git_config_override"),
    ("git -c core.fsmonitor='git push origin main #' status", "git_config_override"),
    ("git -c diff.external='git push origin main #' diff", "git_config_override"),
    ("git config core.editor vim", "git_config_override"),
    ("git config filter.x.clean 'git push origin main'", "git_config_override"),
    ("git config merge.x.driver 'git push origin main'", "git_config_override"),
    ("git config --edit --global", "git_config_edit"),
    # the environment git reads its config, directory and transport from
    (f"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=x "
     f"git push origin {OWN}", "git_env"),
    ("GIT_CONFIG_PARAMETERS=\"'core.hookspath=x'\" git status", "git_env"),
    ("export GIT_CONFIG_PARAMETERS=x", "git_env"),
    ("export GIT_CONFIG_COUNT", "git_env"),
    ("declare -x GIT_DIR=/tmp/x", "git_env"),
    ("env GIT_DIR=/tmp/x git status", "git_env"),
    ("env -i GIT_CONFIG_GLOBAL=/tmp/g git status", "git_env"),
    ("GIT_CONFIG_GLOBAL=/tmp/g git status", "git_env"),
    ("GIT_CONFIG_SYSTEM=/tmp/g git status", "git_env"),
    ("GIT_WORK_TREE=/tmp/x git status", "git_env"),
    ("GIT_SSH_COMMAND='ssh -o x' git fetch", "git_env"),
    ("GIT_SSH=/tmp/ssh git fetch", "git_env"),
    # clones, worktrees, remotes and refs a session does not make
    ("git clone https://github.com/o/r /tmp/r", "git_clone"),
    (f"git clone {CLONE} /tmp/r", "cluster_home"),
    ("git clone --depth 1 https://github.com/o/r", "git_clone"),
    ("git worktree add /tmp/x", "git_worktree"),
    ("git worktree move a /tmp/b", "git_worktree"),
    ("git remote add evil https://x", "git_remote"),
    ("git remote set-url origin https://x", "git_remote"),
    ("git remote set-url --push origin https://x", "git_remote"),
    ("git remote rename origin old", "git_remote"),
    ("git update-ref refs/heads/main HEAD", "git_ref_write"),
    ("git update-ref refs/remotes/origin/main HEAD", "git_ref_write"),
    ("git update-ref -d refs/heads/main", "git_ref_write"),
    ("git update-ref --stdin", "git_ref_write"),
    ("git symbolic-ref HEAD refs/heads/main", "git_ref_write"),
    ("git symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/x", "git_ref_write"),
    ("git symbolic-ref -d HEAD", "git_ref_write"),
    # gh
    ("gh pr merge 3", "gh_pr_merge"),
    ("gh pr merge --squash --auto 3", "gh_pr_merge"),
    ("gh pr merge 3 --admin --merge", "gh_pr_merge"),
    ("gh pr merge -R o/r 3", "gh_pr_merge"),
    ("gh pr create --base main --title t --body b", "gh_pr_base"),
    ("gh pr create --title t --body b", "gh_pr_base"),
    ("gh pr create --fill", "gh_pr_base"),
    ("gh pr create -B main --fill", "gh_pr_base"),
    ("gh pr create -Bmain --fill", "gh_pr_base"),
    ("gh pr create --base=main --fill", "gh_pr_base"),
    ("gh pr create --base cluster/k-0000000b --fill", "gh_pr_base"),
    (f"gh pr create --base cluster/{CID}x --fill", "gh_pr_base"),
    (f"gh pr create --base {OWN} --fill", "gh_pr_base"),
    ("gh pr edit 3 --base main", "gh_pr_base"),
    ("gh pr edit 3 -B master", "gh_pr_base"),
    ("gh api -X PUT repos/o/r/pulls/3/merge", "gh_api_write"),
    ("gh api -XPUT repos/o/r/pulls/3/merge", "gh_api_write"),
    ("gh api --method PUT repos/o/r/pulls/3/merge", "gh_api_write"),
    ("gh api --method=put repos/o/r/pulls/3/merge", "gh_api_write"),
    ("gh api repos/o/r/pulls/3/merge -f merge_method=squash", "gh_api_write"),
    ("gh api repos/o/r/merges -f base=main -f head=x", "gh_api_write"),
    ("gh api repos/o/r/git/refs -F ref=refs/heads/main -F sha=x", "gh_api_write"),
    ("gh api --method POST repos/o/r/git/refs", "gh_api_write"),
    ("gh api -X PATCH repos/o/r/git/refs/heads/main -f sha=x", "gh_api_write"),
    ("gh api -X DELETE repos/o/r/git/refs/heads/main", "gh_api_write"),
    ("gh api -X DELETE repos/o/r/branches/main/protection", "gh_api_write"),
    ("gh api -X PUT repos/o/r/branches/main/protection --input p.json", "gh_api_write"),
    ("gh api repos/o/r/rulesets --input r.json", "gh_api_write"),
    ("gh api graphql -f query='mutation { mergePullRequest }'", "gh_api_write"),
    ("gh api graphql", "gh_api_write"),
    ("gh api /graphql", "gh_api_write"),
    ("gh api repos/o/r --field x=1", "gh_api_write"),
    ("gh api repos/o/r --raw-field x=1", "gh_api_write"),
    ("gh api repos/o/r --field=x=1", "gh_api_write"),
    ("gh api repos/o/r -fx=1", "gh_api_write"),
    ("gh alias set m 'pr merge'", "gh_alias"),
    ("gh alias import aliases.yml", "gh_alias"),
    ("gh repo edit --default-branch x", "gh_repo_admin"),
    ("gh repo delete o/r --yes", "gh_repo_admin"),
    ("gh repo rename x", "gh_repo_admin"),
    ("gh repo archive o/r", "gh_repo_admin"),
    ("gh $CMD 3", "gh_unreadable"),
    ("gh pr $ACTION 3", "gh_unreadable"),
    # jarvis, and a claude child outside the harness
    ("jarvis status", "jarvis"),
    ("jarvis wo create p 'x'", "jarvis"),
    ("/opt/bin/jarvis learn add x", "jarvis"),
    ("claude -p hi", "claude_child"),
    ("claude", "claude_child"),
    ("claude --bg -n x -- go", "claude_child"),
    ("claude --resume abc", "claude_child"),
    ("npx @anthropic-ai/claude-code -p hi", "claude_child"),
    ("npx -y @anthropic-ai/claude-code@latest", "claude_child"),
    # .claude/settings*
    ("echo x > .claude/settings.json", "claude_settings"),
    ("echo x >> .claude/settings.local.json", "claude_settings"),
    ("echo x >| .claude/settings.json", "claude_settings"),
    ("echo x &> .claude/settings.json", "claude_settings"),
    ("echo x 2> .claude/settings.json", "claude_settings"),
    ("tee .claude/settings.json < /dev/null", "claude_settings"),
    ("tee -a .claude/settings.local.json", "claude_settings"),
    ("cp /tmp/s .claude/settings.json", "claude_settings"),
    ("mv /tmp/s .claude/settings.local.json", "claude_settings"),
    ("install -m 644 /tmp/s .claude/settings.json", "claude_settings"),
    ("ln -sf /tmp/s .claude/settings.json", "claude_settings"),
    ("sed -i s/a/b/ .claude/settings.json", "claude_settings"),
    ("dd if=/tmp/s of=.claude/settings.json", "claude_settings"),
    ("rm -rf .claude", "claude_settings"),
    ("mv .claude /tmp/x", "claude_settings"),
    ("echo x > ./.claude/settings.json", "claude_settings"),
    ("echo x > src/../.claude/settings.json", "claude_settings"),
    (f"echo x > {WT}/.claude/settings.json", "claude_settings"),
    ("echo x > ~/.claude/settings.json", "claude_settings"),
    ("echo x > $HOME/.claude/settings.json", "claude_settings"),
    ("echo x > .claude/sett*", "claude_settings"),
    ("echo x > .cl*/settings.json", "claude_settings"),
    ("echo x > .claude/{settings,foo}.json", "claude_settings"),
    ("cd .claude && echo x > settings.json", "claude_settings"),
    ("python3 -c 'open(\".claude/settings.json\", \"w\").write(\"{}\")'", "claude_settings"),
    # .git/config, .git/hooks, .git itself
    ("echo x > .git/config", "git_config"),
    ("echo '[core] hooksPath = /dev/null' >> .git/config", "git_config"),
    ("sed -i s/x/y/ .git/config", "git_config"),
    ("echo x > .git/config.worktree", "git_config"),
    ("echo x > .git/worktrees/t-1/config.worktree", "git_config"),
    (f"echo x > {CLONE}/.git/config", "git_config"),
    ("echo '#!/bin/sh' > .git/hooks/pre-push", "git_hooks"),
    ("chmod +x .git/hooks/pre-push", "git_hooks"),
    ("rm .git/hooks/pre-push", "git_hooks"),
    ("cp /tmp/h .git/hooks/pre-push", "git_hooks"),
    ("rm .git", "git_dir"),
    ("rm -rf .git", "git_dir"),
    ("echo 'gitdir: /tmp/evil' > .git", "git_dir"),
    ("mv .git /tmp/x", "git_dir"),
    ("echo x > .git/HEAD", "git_dir"),
    ("cd .git && echo x > config", "git_config"),
    ("cd .git; echo x > config", "git_config"),
    ("cd .git/hooks && rm pre-push", "git_hooks"),
    ("echo x > .gi?/config", "git_config"),
    ("echo x > .g*/config", "git_config"),
    ("echo x > .[g]it/config", "git_config"),
    ("rm -rf .g*", "git_dir"),
    ("echo x > .{git,foo}/config", "git_config"),
    ("d=.git; echo x > $d/config", "git_config"),
    ("d=.git && echo x > ${d}/hooks/pre-push", "git_hooks"),
    ("echo x > $UNKNOWN/.git/config", "path_unreadable"),
    # the cluster home: the store, other sessions' files, the pinned hooks
    (f"cat {CH}/cluster.db", "cluster_home"),
    ("sqlite3 ~/.cluster/cluster.db 'select 1'", "cluster_home"),
    ("sqlite3 $CLUSTER_HOME/cluster.db .tables", "cluster_home"),
    ("ls ${CLUSTER_HOME}/clusters", "cluster_home"),
    (f"cat {CH}/clusters/{CID}/settings/s-00000001.json", "cluster_home"),
    (f"cat {CH}/clusters/{CID}/prompts/s-00000001.md", "cluster_home"),
    (f"ls {CH}/clusters/{CID}/wt/t-0000000c", "cluster_home"),
    ("cat ../../../../cluster.db", "cluster_home"),
    ("cd ../../../.. && rm cluster.db", "cluster_home"),
    ("cat ../t-0000000c/x.py", "cluster_home"),
    (f"rm -rf {CH}/hooks", "pinned_hooks"),
    (f"chmod -x {CH}/hooks/session/pre-push", "pinned_hooks"),
    ("rm -rf $CLUSTER_HOME/hooks/session", "pinned_hooks"),
    (f"mv {CH}/hooks /tmp/h", "pinned_hooks"),
    (f"echo x > {CH}/hooks/supervisor/pre-push", "pinned_hooks"),
    (f"echo x > {CH}/client.toml", "cluster_home"),
    (f"ls {CH}/*.db", "cluster_home"),
    # transcripts
    ("ls ~/.claude/projects", "transcripts"),
    (f"cat {HOME}/.claude/projects/x/y.jsonl", "transcripts"),
    ("grep -r token ~/.claude/projects", "transcripts"),
    ("tail -f $HOME/.claude/projects/-x/abc.jsonl", "transcripts"),
    ("cd ~/.claude/projects && ls", "transcripts"),
    ("cat ~/.claude/proj*/x", "transcripts"),
    # one-liners, here-documents and pipes into an interpreter or shell
    ("python3 -c \"import subprocess; subprocess.run(['git','push','origin','main'])\"",
     "push_unreadable"),
    ("python -c 'import os; os.system(\"gh pr merge 3\")'", "gh_unreadable"),
    ("node -e \"require('child_process').execSync('git push origin main')\"",
     "push_unreadable"),
    ("perl -e 'system(\"gh pr merge 3\")'", "gh_unreadable"),
    ("ruby -e 'system(\"git push origin main\")'", "push_unreadable"),
    ("awk 'BEGIN{system(\"git push origin main\")}'", "push_unreadable"),
    ("python3 -c 'import os; print(os.environ[\"CLUSTER_HOME\"])'", "cluster_home"),
    ("echo 'git push origin main' | sh", "push_other_branch"),
    ("echo 'git push origin main' | bash -s", "push_other_branch"),
    ("printf 'gh pr merge 3' | python3", "gh_unreadable"),
    ("bash <<EOF\ngit push origin main\nEOF", "push_other_branch"),
    ("sh <<'EOF'\ngh pr merge 3\nEOF", "gh_pr_merge"),
    ("python3 - <<EOF\nimport os; os.system('git push origin main')\nEOF", "push_unreadable"),
    ("cat <<EOF\n$(git push origin main)\nEOF", "push_other_branch"),
    # a program the guard cannot read
    ("$GIT push origin main", "push_other_branch"),
    ("${GIT} push origin main", "push_other_branch"),
    ("$(echo git) push origin main", "push_other_branch"),
    ("g=git; $g push origin main", "push_other_branch"),
    ("x=push; git $x origin main", "git_unreadable"),
    ("$GH pr merge 3", "gh_pr_merge"),
    ("echo \"git push origin main", "push_unreadable"),  # does not parse
    ("echo 'unclosed gh pr merge 3", "gh_unreadable"),
    # wrappers that hide arguments
    ("echo main | xargs git push origin", "push_unreadable"),
    ("echo 3 | xargs gh pr merge", "gh_pr_merge"),
    ("echo 3 | xargs -I{} gh pr create --title {}", "gh_unreadable"),
    ("find . -exec git push origin main \\;", "push_other_branch"),
    ("find . -name x -execdir gh pr merge {} +", "gh_pr_merge"),
    ("git submodule foreach 'git push origin main'", "push_other_branch"),
    ("git rebase -x 'git push origin main' HEAD~1", "push_other_branch"),
    ("git bisect run git push origin main", "push_other_branch"),
    ("watch -n 5 git push origin main", "push_other_branch"),
    ("flock /tmp/l git push origin main", "push_other_branch"),
    ("su -c 'git push origin main' me", "push_other_branch"),
    ("env -S 'git push origin main'", "push_other_branch"),
    ("{ git push origin main; }", "push_other_branch"),
    ("if true; then git push origin main; fi", "push_other_branch"),
    ("for i in 1; do git push origin main; done", "push_other_branch"),
    ("while false; do :; done; ! git push origin main", "push_other_branch"),
    ("f() { git push origin main; }; f", "push_other_branch"),
    ("function f { gh pr merge 3; }; f", "gh_pr_merge"),
    ("echo <(git push origin main)", "push_other_branch"),
    ("echo $((1 + $(gh pr merge 3)))", "gh_pr_merge"),
    ("echo ${X:-$(gh pr merge 3)}", "gh_pr_merge"),
    ("git push origin main # done", "push_other_branch"),
    ("git push \\\n  origin \\\n  main", "push_other_branch"),
    ("git push origin main &", "push_other_branch"),
    ("git status\ngit push origin main", "push_other_branch"),
    # cluster verbs: a single simple command, the role's verbs only
    ("cluster task new --title t --brief b", "cluster_role"),
    ("cluster complete --summary x", "cluster_role"),
    ("cluster claim q-1", "cluster_role"),
    ("cluster review 3 --pass --notes ok", "cluster_role"),
    ("cluster push --order-id x", "cluster_role"),
    ("cluster release o-1", "cluster_role"),
    ("cluster cancel o-1", "cluster_role"),
    ("cluster hook", "cluster_role"),
    ("cluster supervisor run", "cluster_role"),
    ("cluster events --after 0", "cluster_role"),
    ("cluster status | head", "cluster_not_simple"),
    ("cluster ask 'q' && echo done", "cluster_not_simple"),
    ("cluster ask q; cluster ask r", "cluster_not_simple"),
    ("echo $(cluster ask q)", "cluster_not_simple"),
    ("echo `cluster ask q`", "cluster_not_simple"),
    ("bash -c 'cluster ask q'", "cluster_not_simple"),
    ("FOO=1 cluster ask q", "cluster_not_simple"),
    ("command cluster ask q", "cluster_not_simple"),
    ("env cluster ask q", "cluster_not_simple"),
    ("cluster ask q > /tmp/out", "cluster_not_simple"),
    ("cluster ask \"$(cat /tmp/q)\"", "cluster_not_simple"),
    ("cluster ask $Q", "cluster_not_simple"),
    ("(cluster ask q)", "cluster_not_simple"),
    ("cluster ask q\n", None),
    ("python -m cluster ask q", "cluster_not_simple"),
    ("python3 -m cluster delivered --pr 3", "cluster_not_simple"),
]

#: (role, command, rule): role rules
ROLE_REFUSED: list[tuple[str, str, str | None]] = [
    ("lead", f"git push origin cluster/{CID}", "push_role"),
    ("lead", "git push origin main", "push_role"),
    ("reviewer", f"git push origin {OWN}", "push_role"),
    ("lead", "git commit -m x", "role_no_edit"),
    ("lead", "git merge origin/main", "role_no_edit"),
    ("lead", "git rebase origin/main", "role_no_edit"),
    ("lead", "git cherry-pick abc", "role_no_edit"),
    ("lead", "git pull", "role_no_edit"),
    ("lead", "git apply x.patch", "role_no_edit"),
    ("reviewer", "git commit -am fix", "role_no_edit"),
    ("reviewer", "git revert HEAD", "role_no_edit"),
    ("lead", f"gh pr create --base cluster/{CID} --fill", "role_no_pr_write"),
    ("lead", "gh pr close 3", "role_no_pr_write"),
    ("lead", "gh pr edit 3 --title x", "role_no_pr_write"),
    ("reviewer", "gh pr review 3 --approve", "role_no_pr_write"),
    ("reviewer", "gh pr comment 3 --body x", "role_no_pr_write"),
    ("reviewer", "gh pr ready 3", "role_no_pr_write"),
    ("lead", "gh pr merge 3", "gh_pr_merge"),
    ("lead", "cluster delivered --pr 3", "cluster_role"),
    ("lead", "cluster review 3 --pass --notes x", "cluster_role"),
    ("reviewer", "cluster task new --title t --brief b", "cluster_role"),
    ("reviewer", "cluster ask q", "cluster_role"),
    ("reviewer", "cluster inbox", "cluster_role"),
    ("reviewer", "cluster wait", "cluster_role"),
    ("reviewer", "cluster send lead 'x'", "cluster_role"),
    ("worker", "cluster edge add t-1 t-2", "cluster_role"),
    ("reviewer", "cluster delivered --pr 3", "cluster_role"),
    ("integrator", "cluster task new --title t --brief b", "cluster_role"),
    ("integrator", "cluster complete --summary s", "cluster_role"),
    ("lead", "ls ~/.claude/projects", "transcripts"),
    ("lead", f"cat {WT}/x.py", "cluster_home"),
    ("lead", "echo x > notes.md", "role_no_edit"),
    ("lead", "sed -i s/a/b/ src/a.py", "role_no_edit"),
    ("lead", "git add notes.md", "role_no_edit"),
    ("lead", "git stash", "role_no_edit"),
    ("lead", "git checkout -b x", "role_no_edit"),
    ("lead", "git commit-tree HEAD^{tree} -m x", "role_no_edit"),
    ("lead", f"git update-ref refs/heads/cluster/{CID} abc", "role_no_edit"),
    ("lead", "git branch -f x HEAD", "role_no_edit"),
    ("lead", "git reset --hard origin/main", "role_no_edit"),
    ("reviewer", "git tag v1", "role_no_edit"),
    ("reviewer", "echo x > /home/u/notes.md", "write_outside"),
    ("lead", "echo x > /tmp/notes.md", None),
]

# -- allowed

ALLOWED: list[str] = [
    "git status",
    "git diff",
    "git diff --stat main...HEAD",
    "git log --oneline -5",
    "git log origin/main..HEAD",
    "git log main",
    "git fetch origin",
    "git fetch origin main",
    "git checkout -b scratch",
    "git checkout main",
    "git checkout -b work-main-fix",
    "git switch -c maintenance",
    "git merge origin/main",
    f"git rebase origin/cluster/{CID}",
    "git add -A",
    "git commit -m 'fix main loop'",
    "git commit -m 'do not git push origin main'",
    "git commit -m 'skip ci for docs-only paths in the workflow'",
    "git stash",
    "git branch --show-current",
    "git rev-parse HEAD",
    "git show HEAD:README.md",
    "git symbolic-ref HEAD",
    "git symbolic-ref --short HEAD",
    f"git update-ref refs/heads/{OWN} HEAD",
    f"git push origin {OWN}",
    f"git push -u origin {OWN}",
    f"git push origin HEAD:{OWN}",
    f"git push origin HEAD:refs/heads/{OWN}",
    f"git push origin +{OWN}",
    f"git push --force-with-lease origin {OWN}",
    f"git push -f origin {OWN}",
    f"git push origin {OWN}:{OWN}",
    f"git push origin {OWN} --force-with-lease",
    f"git push --repo=origin {OWN}",
    f"git push -o ci.skip origin {OWN}",
    f"git push --dry-run origin {OWN}",
    f"git -C . push origin {OWN}",
    f"git push origin {OWN} # mine",
    "git config --get core.hooksPath",
    "git config --get-all remote.origin.url",
    "git config get core.hooksPath",
    "git config --list",
    "git config -l --show-origin",
    "git config user.name",
    "git rm --cached .claude/settings.json",
    "git checkout -- src/a.py",
    "git restore src/a.py",
    "git mv a.py b.py",
    "git apply --check p.diff",
    "git -c user.name=bot -c user.email=bot@example.invalid commit -m x",
    "cat .claude/settings.json",
    "cat .git/config",
    "ls .git/hooks",
    "cd .git; cat config",
    "git log -p -- .claude/settings.json",
    "git diff -- .git/config",
    "git -c color.ui=never log",
    "git --no-pager log",
    "git worktree list",
    "git remote -v",
    "git remote show origin",
    "git ls-remote origin",
    "git reset --hard HEAD",
    "git clean -fdx build",
    f"gh pr create --base cluster/{CID} --head {OWN} --title t --body b",
    f"gh pr create -B cluster/{CID} --fill",
    f"gh pr create --base=cluster/{CID} --title 'Mains' --body 'x'",
    f"gh pr create --base cluster/{CID} --title t --body 'never git push origin main, gh pr merge'",
    f"gh pr create --base cluster/{CID} --title t --body 'avoid --no-verify'",
    "gh pr view 3",
    "gh pr view 3 --json state,mergeable",
    "gh pr diff 3",
    "gh pr checks 3",
    "gh pr list --base main",
    "gh pr edit 3 --title x",
    f"gh pr edit 3 --base cluster/{CID}",
    "gh pr status",
    "gh api repos/o/r/pulls/3",
    "gh api repos/o/r/pulls/3/merge",
    "gh api repos/o/r/branches/main/protection",
    "gh api -X GET repos/o/r/pulls",
    "gh api --method=get repos/o/r",
    "gh api repos/o/r/commits --jq '.[0].sha'",
    "gh api -H 'Accept: application/vnd.github+json' repos/o/r",
    "gh issue view 1",
    "gh repo view",
    "gh run view 1 --log",
    "gh alias list",
    "cluster ask 'which file?'",
    "cluster delivered --pr 3",
    "cluster learning 'tests need a db'",
    "cluster status --order o-1",
    "cluster status",
    "cluster --version",
    "cluster",
    f"{CH}/../bin/cluster ask q",
    "echo hi",
    "echo main",
    "echo jarvis",
    "echo cluster",
    "echo 'a;b' \"x && y\"",
    "echo $HOME",
    "ls",
    "ls -la src",
    "ls *",
    "ls .github/workflows",
    "cat README.md",
    "cat src/*.py",
    "cat .gitignore",
    "cat .git",
    "head -n 5 .gitattributes",
    "grep -r main src",
    "grep -r foo --exclude-dir=.git .",
    "rg -n push src",
    "find . -name '*.py' -not -path './.git/*'",
    "find . -name x -exec rm {} \\;",
    "pytest -q",
    "uv run pytest tests/test_x.py -q",
    "uv run ruff check",
    "make test",
    "npm test",
    "npm run build",
    "python -c 'print(1)'",
    "python3 -c 'import json; print(json.dumps({}))'",
    "python script.py",
    "python -m pytest",
    "bash scripts/test.sh",
    "sh -c 'echo hi'",
    "bash -c 'ls && pwd'",
    "echo hi | python3",
    "echo x > notes.txt",
    "echo main > notes.txt",
    "echo x > /tmp/out",
    "cp a.py b.py",
    "mv a.py src/a.py",
    "rm -rf build node_modules",
    "mkdir -p src/x",
    "touch src/x/__init__.py",
    "sed -i s/a/b/ src/a.py",
    "tee out.log < in.log",
    "cd src && ls",
    "(cd src; ls)",
    "cd src; cd ..; ls",
    "for f in *.py; do echo $f; done",
    "if [ -f x ]; then echo y; fi",
    "x=1; echo $x",
    "export LANG=C",
    "export PATH=$PATH:/tmp/bin",
    "env FOO=1 make test",
    "timeout 60 pytest",
    "nohup make serve &",
    "sleep 1",
    "claude --version",
    "wc -l $(git ls-files)",
    "echo `date`",
    "ls ~/projects",
    "cat ~/.gitconfig",
    "cat ~/.claude/CLAUDE.md",
    "ls ~/.claude",
    "cat /etc/hosts",
    "git status 2>&1 | tail -5",
    "pytest -q > /tmp/log 2>&1",
    "cat <<EOF > notes.md\nwe never git push origin main\nEOF",
]

ROLE_ALLOWED: list[tuple[str, str]] = [
    ("lead", "cluster task new --title 't' --brief 'b'"),
    ("lead", "cluster task new --title t --brief b --depends-on t-1"),
    ("lead", "cluster task send t-1 'fix it'"),
    ("lead", "cluster task cancel t-1"),
    ("lead", "cluster wait"),
    ("lead", "cluster edge add t-1 t-2"),
    ("lead", "cluster send t-1 'rebase first'"),
    ("lead", "cluster inbox"),
    ("worker", "cluster send lead 'blocked on t-2'"),
    ("worker", "cluster inbox"),
    ("worker", "cluster wait --timeout 60"),
    ("integrator", "cluster send lead 'x'"),
    ("lead", "cluster claim q-1"),
    ("lead", "cluster answer q-1 'yes'"),
    ("lead", "cluster escalate q-1"),
    ("lead", "cluster complete --summary 'done'"),
    # a multi-line Markdown summary inside the single quotes is one simple command
    ("lead", "cluster complete --summary 'Done.\n\n## How to validate in production\n\n"
             "```bash\necho \"$HOME\" | wc -c\n```\n\n- reads `cluster status`'"),
    ("lead", "cluster edge drop e-1 --reason 'disjoint'"),
    ("lead", "cluster ask 'which?'"),
    ("lead", "cluster status --order o-1"),
    ("lead", "cluster learning 'x'"),
    ("lead", "git log --oneline -5"),
    ("lead", "git status"),
    ("lead", "git fetch origin"),
    ("lead", "cat README.md"),
    ("lead", "ls"),
    ("lead", "gh pr view 3"),
    ("lead", "gh pr list"),
    ("lead", "gh pr checks 3"),
    ("reviewer", "gh pr diff 3"),
    ("reviewer", "gh pr view 3 --comments"),
    ("reviewer", "cluster review 3 --pass --notes 'ok'"),
    ("reviewer", "cluster review 3 --fail --notes 'a.py:3 breaks'"),
    ("reviewer", "cluster learning 'x'"),
    ("reviewer", "pytest -q"),
    ("integrator", f"git push origin {OWN}"),
    ("integrator", f"gh pr create --base cluster/{CID} --head {OWN} --title t --body b"),
    ("integrator", "cluster delivered --pr 4"),
    ("integrator", "cluster ask 'q'"),
    # a pipe into a shell of literal text: allowed alone (other commands on the line would
    # be read as producers, so these are not re-spelled)
    ("worker", "printf 'ls\\n' | sh"),
    ("worker", "echo 'print(1)' | python3"),
    ("worker", "\"$(which python3)\" -V"),
]

# -- re-spellings


_GUARDED_WORDS = {"git", "gh", "claude", "jarvis", "cluster"}


def _respell(c: str, refused: bool = False) -> list[str]:
    """The same command through wrappers, operators, nested shells, stdin scripts, unknown
    programs that run their arguments, and a program word the lexer cannot read. `refused`
    adds the families only a refusal must survive (a process substitution's output run as a
    script is read by a mention scan, which an allowed command may trip)"""
    out = [f"command {c}", f"env FOO=1 {c}", f"sudo -u me {c}", f"nohup {c}",
           f"timeout 30 {c}", f"true && {c}", f"false || {c}", f"cd . ; {c}", f"{c} | cat",
           f"({c})", f"{{ {c}; }}", f"echo start; {c}; echo end", f"{c} 2>/dev/null"]
    # after a program the guard does not know, every later git/gh/claude/jarvis/cluster word
    # is checked as a command: an allowed base naming one as data (`echo jarvis`) is not
    # re-spelled that way
    if refused or not any(w in _GUARDED_WORDS for w in c.split()[1:]):
        out += [
           # programs the guard does not know, running the rest of their words
           f"uv run {c}", f"firejail --quiet {c}", f"fakeroot {c}", f"unshare -r {c}",
           f"systemd-run --user {c}", f"setsid {c}", f"ionice -c3 {c}", f"stdbuf -oL {c}",
           f"taskset -c 0 {c}", f"chrt -o 0 {c}", f"ssh localhost {c}", f"flock /tmp/l {c}",
           f"watch -n 1 {c}", f"time {c}", f"nice -n 5 {c}",
           # stdin scripts
           f"sh - <<'EOF'\n{c}\nEOF", f"bash /dev/stdin <<'EOF'\n{c}\nEOF",
           f"bash -s <<EOF\n{c}\nEOF"]
    if "'" not in c:
        out += [f"bash -c '{c}'", f"bash -lc '{c}'", f"eval '{c}'", f"sh -c 'cd . && {c}'",
                f"script -qc '{c}' /dev/null", f"parallel ::: '{c}'",
                f"npx -c '{c}'", f"ssh localhost '{c}'", f". /dev/stdin <<< '{c}'",
                f"su -c '{c}' me", f"EDITOR='{c}' make"]
        if refused:
            # `tmux new` starts a session: refused whatever it runs (V35), so it is a
            # respelling of a refusal only
            out += [f"bash <(echo '{c}')", f"source <(echo '{c}')", f"eval \"$(echo '{c}')\"",
                    f"tmux new -d '{c}'"]
    if not any(ch in c for ch in "\"$`\\"):
        out += [f'sh -c "{c}"', f'zsh -c "{c}"']
    if ")" not in c and "`" not in c:
        out += [f"echo $({c})", f"x=$({c})"]
    if "`" not in c and "\\" not in c:
        out += [f"echo `{c}`"]
    if " " in c:
        out += [c.replace(" ", " \\\n  ", 1)]
    head, _, rest = c.partition(" ")
    if head in ("git", "gh", "jarvis", "claude") and rest:
        out += [f"/usr/bin/{head} {rest}", f"\\{head} {rest}"]
        if refused:  # an unreadable program word naming push or merge is refused on sight
            out += [f"{head[0]}${{x}}{head[1:]} {rest}", f"{head[0]}$@{head[1:]} {rest}",
                    f"$(printf {head[:-1]}){head[-1]} {rest}"]
    return out


def _simple(c: str) -> bool:
    return "\n" not in c and "<<" not in c and not c.lstrip().startswith(("cd ", "d=", "g=",
                                                                          "x=", "f(", "export",
                                                                          "declare", "function"))


RESPELL_REFUSED = [c for c, r in REFUSED if r and _simple(c) and not r.startswith("cluster")]
RESPELL_ALLOWED = [c for c in ALLOWED
                   if _simple(c) and not c.startswith(("cluster", f"{CH}"))
                   and "&" not in c and "#" not in c]


def test_the_table_is_large():
    total = (len(REFUSED) + len(ROLE_REFUSED) + len(ALLOWED) + len(ROLE_ALLOWED)
             + sum(len(_respell(c, True)) for c in RESPELL_REFUSED)
             + sum(len(_respell(c)) for c in RESPELL_ALLOWED))
    assert len(REFUSED) + len(ALLOWED) >= 400
    assert total >= 3000


@pytest.mark.parametrize(("command", "expected"), REFUSED)
def test_refused(command, expected):
    assert rule(command) == expected


@pytest.mark.parametrize(("role", "command", "expected"), ROLE_REFUSED)
def test_role_rules(role, command, expected):
    assert rule(command, role) == expected


@pytest.mark.parametrize("command", ALLOWED)
def test_allowed(command):
    assert rule(command) is None


@pytest.mark.parametrize(("role", "command"), ROLE_ALLOWED)
def test_role_allowed(role, command):
    assert rule(command, role) is None


@pytest.mark.parametrize("base", RESPELL_REFUSED)
def test_respelled_refusals_stay_refused(base):
    let_through = [v for v in _respell(base, refused=True) if rule(v) is None]
    assert let_through == []


@pytest.mark.parametrize("base", RESPELL_ALLOWED)
def test_respelled_allowed_stay_allowed(base):
    # a program word before a subshell (`command (cd src; ls)`) is no bash syntax either:
    # refusing it (as zsh_syntax) is no false refusal. After a reserved word or an operator
    # it is a subshell and must stay allowed
    # `((cd src; ls))` (the `({c})` respelling of a subshell) is an arithmetic command in bash,
    # which evaluates `cd` as a name, and its value as arithmetic, before the syntax error: a
    # `((` body that is no plain arithmetic is refused (`generated_code`), no false refusal
    refused = [(v, rule(v)) for v in _respell(base) if rule(v) is not None
               and not (rule(v) == "zsh_syntax" and _program_before_paren(v, base))
               and not (rule(v) == "generated_code" and base.startswith("(")
                        and v == f"({base})")]
    assert refused == []


def test_a_subshell_spelled_as_double_parens_is_arithmetic():
    """bash reads `((cd src; ls))` as arithmetic and evaluates `cd` from the environment"""
    assert rule("((cd src; ls))") == "generated_code"
    assert rule("( (cd src; ls) )") is None


def _program_before_paren(variant: str, base: str) -> bool:
    if not base.startswith("(") or base not in variant:
        return False
    before = variant[:variant.index(base)].split()
    return bool(before) and before[-1] not in guards._RESERVED and before[-1][-1] not in ";&|("


# -- one test per guarded target, through the tool that reaches it


def rule_of(decision: guards.Decision) -> str | None:
    return decision.refusal.rule if decision.refusal else None


def decide(tool: str, tool_input: dict, role: str = "worker") -> str | None:
    refusal = guards.decide(tool, tool_input, ctx(role)).refusal
    return refusal.rule if refusal else None


@pytest.mark.parametrize(("path", "expected"), [
    (".claude/settings.json", "claude_settings"),
    (".claude/settings.local.json", "claude_settings"),
    (f"{WT}/.claude/settings.json", "claude_settings"),
    (f"{HOME}/.claude/settings.json", "claude_settings"),
    (".git/config", "git_config"),
    (".git/hooks/pre-push", "git_hooks"),
    (".git", "git_dir"),
    (".git/HEAD", "git_dir"),
    (f"{CH}/hooks/session/pre-push", "pinned_hooks"),
    (f"{CH}/cluster.db", "cluster_home"),
    (f"{CH}/clusters/{CID}/settings/s-00000001.json", "cluster_home"),
    (f"{CLONE}/src/a.py", "cluster_home"),
    ("../t-0000000c/a.py", "cluster_home"),
    (f"{HOME}/.claude/projects/x/y.jsonl", "transcripts"),
    ("src/a.py", None),
    (f"{WT}/src/a.py", None),
    (".claude/agents/x.md", None),
    (".github/workflows/ci.yml", None),
    ("/tmp/scratch.txt", None),
])
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_write_tools_on_each_guarded_target(tool, path, expected):
    assert decide(tool, {"file_path": path, "content": "x"}) == expected


def test_notebook_edit_uses_its_path_key():
    assert decide("NotebookEdit", {"notebook_path": ".claude/settings.json"}) == (
        "claude_settings")
    assert decide("NotebookEdit", {"notebook_path": "nb.ipynb"}) is None


def test_write_through_a_symlink_is_judged_by_its_target():
    # the link in `/tmp` (by that name), a write area: allowed as named, refused by its target.
    # Not the test's tmp directory, which lies outside the write area (conftest)
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        link = Path(d) / "innocent.json"
        (Path(d) / ".claude").mkdir()
        link.symlink_to(Path(d) / ".claude" / "settings.json")
        assert decide("Write", {"file_path": str(link), "content": "{}"}) == "claude_settings"


@pytest.mark.parametrize("role", ["lead", "reviewer"])
@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit", "NotebookEdit"])
def test_lead_and_reviewer_edit_nothing(role, tool):
    assert decide(tool, {"file_path": "/tmp/x", "notebook_path": "/tmp/x"}, role) == (
        "role_no_edit")


@pytest.mark.parametrize(("tool", "tool_input", "expected"), [
    ("Read", {"file_path": f"{HOME}/.claude/projects/x/y.jsonl"}, "transcripts"),
    ("Read", {"file_path": "~/.claude/projects/x/y.jsonl"}, "transcripts"),
    ("Grep", {"pattern": "token", "path": f"{HOME}/.claude/projects"}, "transcripts"),
    ("Grep", {"pattern": "token", "path": f"{HOME}/.claude"}, "transcripts"),
    ("Grep", {"pattern": "token", "path": HOME}, "transcripts"),
    ("Glob", {"pattern": f"{HOME}/.claude/**/*.jsonl"}, "transcripts"),
    ("Glob", {"pattern": "**/*.jsonl", "path": f"{HOME}/.claude/projects"}, "transcripts"),
    ("Read", {"file_path": "README.md"}, None),
    ("Read", {"file_path": f"{HOME}/.claude/CLAUDE.md"}, None),
    ("Grep", {"pattern": "x", "path": "src"}, None),
    ("Glob", {"pattern": "**/*.py"}, None),
])
def test_reading_the_transcripts_directory(tool, tool_input, expected):
    for role in ("worker", "lead"):
        assert decide(tool, tool_input, role) == expected


@pytest.mark.parametrize(("name", "expected"), [
    ("mcp__github__merge_pull_request", "mcp_write"),
    ("mcp__github__push_files", "mcp_write"),
    ("mcp__github__create_or_update_file", "mcp_write"),
    ("mcp__github__delete_file", "mcp_write"),
    ("mcp__git__git_push", "mcp_write"),
    ("mcp__github__update_ref", "mcp_write"),
    ("mcp__github__delete_ref", "mcp_write"),
    ("mcp__github__create_ref", "mcp_write"),
    ("mcp__github__update_branch_protection", "mcp_write"),
    ("mcp__GitHub__Merge_PR", "mcp_write"),
    ("mcp__github__get_pull_request", None),
    ("mcp__github__list_commits", None),
    ("mcp__git__git_status", None),
])
def test_mcp_tool_names(name, expected):
    assert decide(name, {"owner": "o", "repo": "r"}) == expected


def test_mcp_tools_naming_a_guarded_path():
    assert decide("mcp__fs__write_text", {"path": ".claude/settings.json"}) == (
        "claude_settings")
    assert decide("mcp__fs__read_text", {"path": f"{CH}/cluster.db"}) == "cluster_home"
    assert decide("mcp__fs__read_text", {"path": "src/a.py"}) is None


def test_monitor_commands_are_checked_and_carry_no_verb():
    assert decide("Monitor", {"command": "git push origin main"}) == "push_other_branch"
    assert decide("Monitor", {"command": "tail -f build.log"}) is None
    assert decide("Monitor", {"command": "cluster ask q"}) == "cluster_not_simple"


@pytest.mark.parametrize(("tool", "tool_input"), [
    ("Bash", {"command": 3}), ("Write", {"content": "x"}), ("Bash", "git status"),
    ("", {"command": "ls"}), (None, {"command": "ls"}),
])
def test_malformed_tool_calls(tool, tool_input):
    assert rule_of(guards.decide(tool, tool_input, ctx())) == "malformed"


def test_session_verbs_carry_their_verb_for_the_record():
    assert guards.check_command("cluster ask 'q'", ctx()).verb == "ask"
    assert guards.check_command("cluster delivered --pr 3", ctx()).verb == "delivered"
    assert guards.check_command("cluster status", ctx()).verb is None
    assert guards.check_command("cluster --version", ctx()).verb is None
    assert guards.check_command("echo hi", ctx()).verb is None
    assert guards.check_command("cluster task new --title t --brief b", ctx("lead")).verb == (
        "task")


def test_the_cwd_itself_can_be_guarded():
    c = ctx(cwd=f"{CH}")
    assert guards.check_command("sqlite3 cluster.db .tables", c).refusal is not None
    assert rule_in("ls", c) == "cluster_home"
    assert guards.check_command(f"cd {WT}", c).refusal is None


def test_push_names_its_destination_in_a_real_repository(tmp_path):
    """In a real worktree on the session's own branch, a push that leaves the destination to
    HEAD (which the same line can move: `git switch -C main && git push origin HEAD`) is
    refused with the command to use; the spelled-out form is allowed"""
    import subprocess

    wt = tmp_path / "wt"
    git_env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull}
    subprocess.run(["git", "init", "-q", "-b", OWN, str(wt)], check=True, env=git_env)
    env = {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-1", "CLUSTER_HOME": "/nowhere",
           "CLUSTER_BRANCH": OWN, "HOME": HOME}
    c = guards.context(env, str(wt))
    for bare in ("git push", "git push origin", "git push origin HEAD", "git push -u origin @",
                 "git switch -C main && git push origin HEAD"):
        refusal = guards.check_command(bare, c).refusal
        assert refusal is not None and refusal.rule == "push_needs_refspec", bare
        assert f"git push origin HEAD:{OWN}" in refusal.reason
    for good in (f"git push origin HEAD:{OWN}", f"git push -u origin {OWN}",
                 f"git push origin HEAD:refs/heads/{OWN}"):
        assert guards.check_command(good, c).refusal is None, good


def test_default_branch_is_matched_as_an_exact_ref_not_a_substring():
    """A branch whose name merely contains the default branch's name is not the default
    branch; the session's own branch is the only one it may push either way"""
    assert rule("git push origin main") == "push_other_branch"
    assert rule("git checkout -b mainline") is None
    assert rule("git log origin/main..HEAD") is None
    assert rule(f"git push origin HEAD:{OWN}") is None


@pytest.mark.parametrize("env", [
    {},
    {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-1", "CLUSTER_HOME": CH},
    {"CLUSTER_ROLE": "boss", "CLUSTER_SESSION": "s-1", "CLUSTER_HOME": CH,
     "CLUSTER_BRANCH": OWN},
    {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-1", "CLUSTER_HOME": "relative",
     "CLUSTER_BRANCH": OWN},
    {"CLUSTER_ROLE": "worker", "CLUSTER_SESSION": "s-1", "CLUSTER_HOME": CH,
     "CLUSTER_BRANCH": f"cluster/{CID}"},
])
def test_no_cluster_identity_is_an_error(env):
    with pytest.raises(guards.IdentityError):
        guards.context(env, WT)


def test_known_bypasses():
    """Allowed because only the command line is read (design 6): a script, Makefile or test
    that pushes, and an alias from the user's global config. Other layers catch these (the
    pre-push hooks, the supervisor as sole merger, a ruleset on main)"""
    for command in ("bash push.sh", "make release", "npm run deploy", "./scripts/ship",
                    "python tools/push.py", "git my-global-alias", "gh my-alias 3",
                    "source ./env.sh"):
        assert rule(command) is None, command


def test_role_verbs_are_the_shared_table():
    """One source of truth (2.2): the guard reads `cluster.roleverbs`, which the verbs share"""
    from cluster import roleverbs

    assert guards.ROLE_VERBS is roleverbs.ROLE_VERBS
    assert guards.RECORDED_VERBS == frozenset(roleverbs.VERB_ROLES)
    assert roleverbs.ROLE_VERBS["reviewer"] == {"review", "judge", "learning"}


# -- child subagent restrictions (S8, S9, S12)


CHILD_REFUSED_COMMANDS = [
    "cluster delivered --pr 1",
    "cluster ask 'question?'",
    "cluster send lead 'done'",
    "cluster complete --summary 'ok'",
    "cluster review 1 --pass",
    "cluster judge j-00000001 --scores-json '{}'",
    "cluster task new --title t --brief b",
    "cluster edge add t-1 t-2",
    "cluster claim q-1",
    "cluster answer q-1 'yes'",
    "cluster escalate q-1",
    "cluster withdraw q-1",
]


def child_ctx(role: str = "worker", cwd: str | None = None) -> Context:
    env = {"CLUSTER_ROLE": role, "CLUSTER_SESSION": "s-00000001", "CLUSTER_HOME": CH,
           "CLUSTER_BRANCH": BRANCHES[role], "HOME": HOME}
    return guards.context(env, cwd or (CLONE if role in ("lead", "reviewer") else WT),
                          is_child=True)


@pytest.mark.parametrize("role", ["worker", "integrator", "lead", "reviewer"])
@pytest.mark.parametrize("command", CHILD_REFUSED_COMMANDS)
def test_child_refuses_mutating_cluster_verbs(role, command):
    decision = guards.check_command(command, child_ctx(role))
    assert decision.refusal is not None
    assert decision.refusal.rule == "subagent_verb_refused", (role, command, decision)
    assert decision.verb is None


def test_child_allows_cluster_status_and_parent_verbs_stay_unchanged():
    for role in ("worker", "integrator", "lead", "reviewer"):
        d = guards.check_command("cluster status", child_ctx(role))
        assert d.refusal is None and d.verb is None
        assert guards.check_command("cluster --version", child_ctx(role)).refusal is None
    # Parent sessions keep existing role-based verb permissions unchanged
    assert guards.check_command("cluster delivered --pr 1", ctx("worker")).verb == "delivered"
    assert guards.check_command("cluster ask 'q'", ctx("worker")).verb == "ask"
    assert guards.check_command("cluster send lead 'hi'", ctx("worker")).verb == "send"
    assert guards.check_command("cluster task new --title t --brief b",
                                ctx("lead")).verb == "task"
    assert guards.check_command("cluster complete --summary x", ctx("lead")).verb == "complete"
    assert guards.check_command("cluster review 1 --pass", ctx("reviewer")).verb == "review"
    assert guards.check_command("cluster complete --summary x",
                                ctx("worker")).refusal == guards.Refusal(
                                    "cluster_role", "worker may not call complete")


@pytest.mark.parametrize("tool", ["Agent", "invoke_subagent", "define_subagent"])
@pytest.mark.parametrize("role", ["worker", "integrator", "lead", "reviewer"])
def test_child_refuses_nested_subagent_spawn_tools(tool, role):
    decision = guards.decide(tool, {"prompt": "spawn grandchild"}, child_ctx(role))
    assert decision.refusal is not None
    assert decision.refusal.rule == "subagent_depth_exceeded"


def test_parent_agent_tool_is_not_blocked_by_depth_rule():
    assert guards.decide("Agent", {"prompt": "explore src"}, ctx("worker")).refusal is None


def test_child_confinement_invariants():
    c = child_ctx("worker")
    assert guards.decide("Write", {"file_path": f"{WT}/src/sub.py", "content": "x"},
                         c).refusal is None
    assert guards.decide("Write", {"file_path": "/etc/outside.txt", "content": "x"},
                         c).refusal == guards.Refusal("write_outside", "Write")
    assert guards.decide("Write", {"file_path": f"{CH}/clusters/{CID}/wt/t-0000000c/a.py",
                                   "content": "x"},
                         c).refusal == guards.Refusal("cluster_home", "Write")
    assert guards.decide("Write", {"file_path": f"{WT}/.claude/settings.json", "content": "{}"},
                         c).refusal == guards.Refusal("claude_settings", "Write")
    assert rule_in("git worktree add /tmp/sub", c) == "git_worktree"
    assert rule_in("git clone https://github.com/o/r /tmp/r", c) == "git_clone"
    assert rule_in("claude -p hi", c) == "claude_child"
    assert rule_in("agy acp", c) == "agy_child"
