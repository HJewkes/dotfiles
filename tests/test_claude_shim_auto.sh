#!/bin/zsh
# Runs the claude shim with the `auto` profile against fake accounts in a temp home.
# Run: zsh tests/test_claude_shim_auto.sh
ROOT="${0:A:h:h}"
SHIM="$ROOT/dot_local/libexec/claude-shim/executable_claude"
FAILS=0
TMP=$(cd "$(mktemp -d)" && pwd -P)
trap 'chmod -R u+rw "$TMP"; rm -rf "$TMP"' EXIT
H="$TMP/home"
WORK="$TMP/work/repo"
UUID=11111111-2222-3333-4444-555555555555
OTHER=99999999-2222-3333-4444-555555555555
NEW=00000000-2222-3333-4444-555555555555
NL=$'\n'
printf '#!/bin/sh\necho "${CLAUDE_CONFIG_DIR-unset}"\nfor a; do echo "arg:$a"; done\n' > "$TMP/real"
chmod +x "$TMP/real"

check() {
    if eval "$2"; then echo "ok   $1"; else echo "FAIL $1 (got: ${GOT:-})"; FAILS=$((FAILS + 1)); fi
}
dir_of() { [[ $1 == default ]] && print -r -- "$H/.claude" || print -r -- "$H/.claude-profiles/$1"; }
state_of() { [[ $1 == default ]] && print -r -- "$H/.claude.json" || print -r -- "$H/.claude-profiles/$1/.claude.json"; }
usage_file() { print -r -- "$(dir_of $1)/status-cache/sessions/usage-poll.json"; }

# account <name> <login id>: logged in, trusting the work dir, with no usage reading.
account() {
    mkdir -p "$(dir_of $1)/status-cache/sessions"
    jq -n --arg id "$2" --arg cwd "$WORK" '{oauthAccount: {accountUuid: $id, organizationUuid: "org"},
        projects: {($cwd): {hasTrustDialogAccepted: true}}}' > "$(state_of $1)"
    login $1 999999 999999
}
# login <name> <access expiry> <refresh expiry>, both in seconds from now.
login() {
    jq -n --argjson a $2 --argjson r $3 '{claudeAiOauth: {accessToken: "fake", refreshToken: "fake",
        expiresAt: ((now + $a) * 1000 | floor), refreshTokenExpiresAt: ((now + $r) * 1000 | floor)}}' \
        > "$(dir_of $1)/.credentials.json"
}
# usage <name> <seven_day> [five_hour] [age in seconds]
usage() {
    jq -n --argjson w $2 --argjson f ${3:-0} --argjson age ${4:-10} '{session_id: "usage-poll",
        written_at: (now - $age | floor),
        rate_limits: {seven_day: {used_percentage: $w}, five_hour: {used_percentage: $f}}}' > "$(usage_file $1)"
}
rotation() { print -r -- "{\"accountRotation\": $1}" > "$H/.agent-chat/config.json"; }
untrust() { local f=$(state_of $1); jq '.projects = {}' "$f" > "$f.new" && mv "$f.new" "$f"; }
transcript() { mkdir -p "$(dir_of $1)/projects/$2"; : > "$(dir_of $1)/projects/$2/$3.jsonl"; }

# default 50%, alpha 20%, beta 40%: alpha is the pick unless a case changes something.
reset_home() {
    [[ -d $H ]] && chmod -R u+rw "$H" && rm -rf "$H"
    mkdir -p "$H/.config/claude" "$H/.agent-chat" "$WORK/sub"
    echo auto > "$H/.config/claude/default-profile"
    rotation '{"ceilingPct": 90}'
    account default id-default; usage default 50
    account alpha id-alpha; usage alpha 20
    account beta id-beta; usage beta 40
}
in_home() {
    (cd "${CWD:-$WORK}" && env -u CLAUDE_CONFIG_DIR -u CLAUDE_DEFAULT_PROFILE -u CLAUDE_PROFILE_ROOT \
        -u XDG_CONFIG_HOME -u AGENT_CHAT_HOME HOME="$H" CLAUDE_SHIM_REAL="$TMP/real" "$@" 2>&1)
}
launch() { GOT=$(in_home bash "$SHIM" "$@" | head -n1); }
picks() { [[ $GOT == "$(dir_of $1)" ]]; }
falls_back() { [[ $GOT == unset ]]; }

echo "# 1. Explicit config dir"
reset_home
GOT=$(in_home CLAUDE_CONFIG_DIR=/explicit bash "$SHIM" | head -n1)
check "an explicit CLAUDE_CONFIG_DIR wins" '[[ $GOT == /explicit ]]'
GOT=$(in_home CLAUDE_DEFAULT_PROFILE=beta bash "$SHIM" | head -n1)
check "a named profile still resolves as before" 'picks beta'

echo "# 2. Resume keeps its account"
transcript beta some-project $UUID
for args in "--resume $UUID" "-r $UUID" "--resume=$UUID" "-r$UUID" "--session-id $UUID" "--session-id=$UUID" \
    "-p --resume $UUID update" "--session-id $OTHER --resume $UUID" "--model x --resume $UUID"; do
    launch ${=args}
    check "session kept on its account: ${args//$UUID/<uuid>}" 'picks beta'
done
transcript default some-project $OTHER
launch --resume $OTHER
check "a session of the default account stays there" 'falls_back'
launch --resume $NEW
check "an unknown resume uuid falls back" 'falls_back'
for args in "--session-id $NEW" "--session-id=$NEW" "-p hello --session-id $NEW"; do
    launch ${=args}
    check "a session id with no transcript is a new session: ${args//$NEW/<uuid>}" 'picks alpha'
done
launch --bg --session-id $NEW
check "a new session id does not override --bg" 'falls_back'
launch --resume
check "the bare resume picker falls back" 'falls_back'
launch --resume '*'
check "a resume by name falls back" 'falls_back'
KEY=${WORK//[^a-zA-Z0-9]/-}
transcript alpha $KEY $OTHER; transcript default $KEY $UUID; transcript beta $KEY $UUID
touch -t 202001010000 "$(dir_of beta)/projects/$KEY/$UUID.jsonl" "$(dir_of default)/projects/$KEY/$UUID.jsonl"
for flag in --continue -c -pc; do
    launch $flag
    check "$flag uses the newest transcript of this directory" 'picks alpha'
done
for args in "mcp add server -- tool -c file" "--debug mcp add server -- tool -c file" "mcp add server -c file" \
    "--dangerously-skip-permissions mcp add server -- tool -c file" "--model x mcp add server -c file" \
    "--session-id $OTHER mcp list" "-c mcp list"; do
    launch ${=args}
    check "a command ends the scan: ${args//$OTHER/<uuid>}" 'falls_back'
done
reset_home; transcript beta some-project $UUID; transcript beta $KEY $OTHER
for args in "-p -- -c" "-p -- --resume $UUID" "-- --resume foo" "-p -- hello --resume $UUID"; do
    launch ${=args}
    check "words after -- are the prompt: ${args//$UUID/<uuid>}" 'picks alpha'
done
for args in "--add-dir config" "--add-dir $WORK config" "--name update" "-n update" "--append-system-prompt -c" \
    "--append-system-prompt --resume" "--allowedTools Read mcp --model x" "--model"; do
    launch ${=args}
    check "an option's value is only a value: ${args//$WORK/<dir>}" 'picks alpha'
done
launch --add-dir "$WORK" -c
check "an option after a list value is still an option" 'picks beta'
for args in "--some-new-option mcp list" "--worktree mcp list" "-- mcp list"; do
    launch ${=args}
    check "an ambiguous command word falls back: $args" 'falls_back'
done
transcript default $KEY $UUID
touch -t 202001010000 "$(dir_of default)/projects/$KEY/$UUID.jsonl"
CWD="$WORK/sub" launch --continue
check "--continue with no transcript here falls back" 'falls_back'

echo "# 3. Account and install commands"
reset_home
for args in login logout "auth status" setup-token "mcp list" "plugin list" config update doctor --version -v \
    --help "--debug mcp list" "--bg hello"; do
    launch ${=args}
    check "never picks for: $args" 'falls_back'
done

echo "# 4. The pick"
launch
check "a new session takes the lowest weekly use" 'picks alpha'
launch -p "please update the login page"
check "a prompt that mentions a command still picks" 'picks alpha'
usage alpha 20 95; launch
check "a full five_hour window disqualifies" 'picks beta'
usage alpha 20 0 1000; launch
check "a reading over 15 minutes old never wins" 'picks beta'
usage alpha 20 0 800; launch
check "a reading under 15 minutes old can win" 'picks alpha'
for figure in -5 '"5"' null true '[]' nan; do
    usage alpha $figure; launch
    check "a seven_day figure of $figure never wins" 'picks beta'
done
for figure in -5 '"5"'; do
    usage alpha 20 $figure; launch
    check "a five_hour figure of $figure never wins" 'picks beta'
done
usage alpha 20; login alpha -10 -10; launch
check "an expired refresh token is never picked" 'picks beta'
login alpha -10 999; launch
check "an expired access token that can refresh is picked" 'picks alpha'
echo '{}' > "$(dir_of alpha)/.credentials.json"; launch
check "an account with no login is never picked" 'picks beta'
reset_home; rm "$(usage_file alpha)"; launch
check "an account with no reading is never picked" 'picks beta'
reset_home; rotation '{"ceilingPct": 30}'; usage alpha 35; usage beta 25; launch
check "an account under the configured ceiling is picked" 'picks beta'
usage beta 30; launch
check "nothing under the ceiling falls back" 'falls_back'
reset_home; rotation '{"exclude": ["alpha"]}'; launch
check "an account agent-chat excludes is never picked" 'picks beta'
reset_home; account twin id-alpha; usage twin 20; launch
check "two dirs on one login are not a tie" 'picks alpha'
usage alpha 10 0 600; usage twin 70 0 5; launch
check "one login is judged by its freshest reading" 'picks beta'
reset_home; usage default 80; usage alpha 88; usage beta 89; launch
check "the default account at 80% is never picked" 'picks alpha'
account twin id-default; usage twin 80; launch
check "another dir on the default login has the 80% limit too" 'picks alpha'
usage default 79; usage twin 79; launch
check "the default account under 80% can win" 'falls_back'

reset_home; usage alpha 0 30; usage beta 0 10; launch
check "two accounts at 0% are split by lower five_hour" 'picks beta'
usage beta 0 30; launch
check "two accounts equal in both windows are split by name" 'picks alpha'

echo "# 5. Fallback"
reset_home; echo '{broken' > "$(usage_file alpha)"; launch
check "a malformed usage file disqualifies its account" 'picks beta'
for name in default alpha beta; do chmod 000 "$(usage_file $name)"; done; launch
check "unreadable usage files fall back" 'falls_back'
reset_home; echo '{broken' > "$H/.agent-chat/config.json"; launch
check "a malformed agent-chat config falls back" 'falls_back'
reset_home; rm "$H/.agent-chat/config.json"; usage alpha 90; usage beta 89; usage default 85; launch
check "a missing agent-chat config uses its default ceiling" 'picks beta'
reset_home; echo '{broken' > "$H/.claude.json"; launch
check "a malformed default state file falls back" 'falls_back'
rm -rf "$H/.claude-profiles" "$H/.claude" "$H/.claude.json"; launch
check "a home with no accounts falls back" 'falls_back'
reset_home; mkdir -p "$TMP/lone"; cp "$SHIM" "$TMP/lone/claude"
GOT=$(in_home bash "$TMP/lone/claude" | head -n1)
check "a missing helper file falls back" 'falls_back'
mkdir -p "$TMP/nojq"
for tool in bash dirname readlink head tr sh; do ln -sf "$(whence -p $tool)" "$TMP/nojq/$tool"; done
GOT=$(in_home "PATH=$TMP/nojq" bash "$SHIM" | head -n1)
check "a machine without jq falls back" 'falls_back'
mkdir -p "$TMP/hungjq"
printf '#!/bin/sh\necho $$ > "%s"\nexec sleep 20\n' "$TMP/jq.pid" > "$TMP/hungjq/jq"; chmod +x "$TMP/hungjq/jq"
started=$SECONDS; GOT=$(in_home "PATH=$TMP/hungjq:/usr/bin:/bin" bash "$SHIM" | head -n1); took=$((SECONDS - started))
check "a hung jq falls back" 'falls_back'
check "a hung jq holds the launch for about a second" '(( took <= 3 ))'
check "a hung jq is not left running" '[[ -s "$TMP/jq.pid" ]] && ! kill -0 "$(cat "$TMP/jq.pid")" 2>/dev/null'
GOT=$(in_home bash "$SHIM" -p "two words" "")
check "arguments pass through and nothing else is printed" \
    '[[ $GOT == "$(dir_of alpha)${NL}arg:-p${NL}arg:two words${NL}arg:" ]]'

echo "# 6. Trust"
states() { cat "$H/.claude.json" "$H"/.claude-profiles/*/.claude.json | cksum; }
reset_home; untrust alpha; before=$(states); launch
check "the best trusting account beats a lower untrusting one" 'picks beta'
check "no .claude.json is written" '[[ $before == "$(states)" ]]'
untrust beta; launch
check "a trusting default under 80% beats untrusting picks" 'falls_back'
usage default 85; launch
check "an untrusted pick beats a trusting default at 85%" 'picks alpha'
usage default 50 100; launch
check "an untrusted pick beats a trusting default with a full five_hour window" 'picks alpha'
usage default 50 0 1000; launch
check "an untrusted pick beats a trusting default with a stale reading" 'picks alpha'
rotation '{"ceilingPct": 30}'; usage default 50; launch
check "a trusting default over a lower ceiling still spares the prompt" 'falls_back'
rotation '{"ceilingPct": 90}'; untrust default; launch
check "the best pick stands when no account trusts the directory" 'picks alpha'
reset_home; account twin id-alpha; usage twin 20; untrust alpha; launch
check "a login is launched from its dir that trusts the directory" 'picks twin'
reset_home; CWD="$WORK/sub" launch
check "trust in a parent directory counts" 'picks alpha'

echo "# The zsh helper accepts the name"
profile() {
    in_home zsh -fc 'compdef() { :; }; source "$0"; claude-profile "$@"; print -r -- "${CLAUDE_DEFAULT_PROFILE-}"' \
        "$ROOT/dot_zsh/claude.zsh" "$@"
}
rm "$H/.config/claude/default-profile"; GOT=$(profile baseline auto)
check "claude-profile baseline accepts auto" '[[ "$(cat "$H/.config/claude/default-profile")" == auto ]]'
GOT=$(profile auto)
check "claude-profile auto pins the shell without creating a profile" \
    '[[ $GOT == "auto${NL}auto" && ! -e "$H/.claude-profiles/auto" ]]'

exit $FAILS
