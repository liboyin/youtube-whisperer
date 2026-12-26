"""Exercise the devcontainer creation hook with owned paths and stubs that reach no network."""

import json
import shlex
import shutil
import stat
from pathlib import Path

DEVCONTAINER = Path(__file__).resolve().parents[2] / '.devcontainer'


def test_post_create_prepares_state_and_changes_only_the_workspace_parent(run_shell_script):
    """The hook makes private state directories, trusts GitHub's keys and chowns only the workspace parent."""
    runner = run_shell_script
    scripts = runner.cwd / '.devcontainer'
    scripts.mkdir()
    for name in ('setup-github-ssh.sh', 'postCreateCommand.sh'):
        shutil.copy2(DEVCONTAINER / name, scripts / name)
    workspace = runner.cwd / 'workspaces'
    workspace.mkdir()
    hook = scripts / 'postCreateCommand.sh'
    # Relocate the sole absolute workspace path before any shell command can run.
    hook.write_text(hook.read_text().replace('/workspaces', str(workspace)))
    bin_dir = runner.cwd / 'bin'
    bin_dir.mkdir()
    sudo_calls = runner.cwd / 'sudo-calls'
    git_calls = runner.cwd / 'git-calls'
    stubs = {
        'uv': 'exit 0\n',
        'sudo': f'printf "%s\\n" "$*" >> {shlex.quote(str(sudo_calls))}\n',
        # Only GitHub's metadata gets an answer; the installers' scripts are empty, so bash runs nothing.
        'curl': 'case "$*" in *api.github.com/meta*) echo \'{"ssh_keys":["owned-key"]}\';; esac\n',
        'git': f'printf "%s\\n" "$*" >> {shlex.quote(str(git_calls))}\nexit 93\n',
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text('#!/bin/bash\nset -eu\n' + body)
        stub.chmod(0o755)
    state = runner.home / 'persist'
    result = runner(hook, path_dirs=(bin_dir,), env={
        'CLAUDE_CONFIG_DIR': str(state / 'claude'),
        'CODEX_HOME': str(state / 'codex'),
    })
    assert result.returncode == 0, result.stderr
    assert sudo_calls.read_text().splitlines() == [f'chown ubuntu:ubuntu {workspace}']
    assert (runner.home / '.ssh/known_hosts').read_text() == 'github.com owned-key\n'
    for name in ('claude', 'codex'):
        assert stat.S_IMODE((state / name).stat().st_mode) == 0o700
    # The shared workflow is installed from release tags into the repository, never cloned here.
    assert not git_calls.exists()
    assert list(workspace.iterdir()) == []


def test_the_dev_container_runs_the_executable_hook_and_mounts_no_host_data():
    """The hook starts directly, and only the workspace and the Git configuration come from the host."""
    text = '\n'.join(line for line in (DEVCONTAINER / 'devcontainer.json').read_text().splitlines()
                     if not line.lstrip().startswith('//'))
    config = json.loads(text)
    assert config['postCreateCommand'] == './.devcontainer/postCreateCommand.sh'
    assert stat.S_IMODE((DEVCONTAINER / 'postCreateCommand.sh').stat().st_mode) & 0o100
    sources = sorted(mount.split(',')[0] for mount in config['mounts'])
    assert sources == ['source=${localEnv:HOME}/.gitconfig', 'source=${localWorkspaceFolder}']
