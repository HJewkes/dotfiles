# Account choice for the `auto` baseline. Sourced by the claude shim, in a subshell.
#
# auto_config_dir prints the config dir a launch should use, or nothing for
# ~/.claude. Anything it cannot settle prints nothing: starting claude on the
# default account always beats not starting it.
#
# Reads local files only. Usage comes from the reading agent-chat ranks accounts
# by, status-cache/sessions/usage-poll.json in each config dir.
# Runs under macOS bash 3.2, so no mapfile or associative arrays.

AUTO_DEFAULT_DIR="$HOME/.claude"
AUTO_ACCOUNT_LIB=${BASH_SOURCE[0]%/*}

# Commands about an account, the install or an existing background session.
is_account_command() {
  case "$1" in
    login|logout|auth|setup-token|mcp|plugin|plugins|config|update|upgrade|doctor) return 0 ;;
    install|import|gateway|auto-mode|accept-program|purge|remote-control|ultrareview) return 0 ;;
    agents|attach|logs|stop|kill|rm|respawn) return 0 ;;
  esac
  return 1
}

# Options that always take one value, from `claude --help`.
takes_value() {
  case "$1" in
    --agent|--agents|--append-system-prompt|--autocompact|--debug-file|--effort|--environment) return 0 ;;
    --fallback-model|--input-format|--json-schema|--max-budget-usd|--model|-n|--name) return 0 ;;
    --output-format|--permission-mode|--permission-prompts|--plugin-dir|--plugin-url) return 0 ;;
    --remote-control-session-name-prefix|--session-id|--setting-sources|--settings) return 0 ;;
    --system-prompt|--system-prompt-snapshot) return 0 ;;
  esac
  return 1
}

# Options that take one value and then every word up to the next option.
takes_list() {
  case "$1" in
    --add-dir|--allowedTools|--allowed-tools|--betas|--disallowedTools|--disallowed-tools) return 0 ;;
    --file|--mcp-config|--tools) return 0 ;;
  esac
  return 1
}

# Sets LAUNCH_KIND (resume, continue, fallback or pick) and SESSION_ID.
#
# An unknown option, or one whose value is optional, is read as taking none. If the
# next word was its value and names a command, the launch lands on ~/.claude; the
# other reading could run a real command against whichever account was picked.
classify_launch() {
  LAUNCH_KIND=pick SESSION_ID=
  while (( $# )); do
    case "$1" in
      # Claude takes no options after --, but still runs a command named there.
      --) is_account_command "${2:-}" && LAUNCH_KIND=fallback SESSION_ID=; return ;;
      -r|-pr|--resume) LAUNCH_KIND=resume SESSION_ID=${2:-}; return ;;
      --resume=*) LAUNCH_KIND=resume SESSION_ID=${1#*=}; return ;;
      -r?*) LAUNCH_KIND=resume SESSION_ID=${1#-r}; return ;;
      -c|-cp|-pc|--continue) LAUNCH_KIND=continue ;;
      --session-id) SESSION_ID=${2:-} ;;
      --session-id=*) SESSION_ID=${1#*=} ;;
      -h|--help|-v|--version|--bg|--background|--cloud|--cloud=*|--from-pr|--from-pr=*|--teleport|--teleport=*)
        [[ "$LAUNCH_KIND" == pick ]] && LAUNCH_KIND=fallback ;;
    esac
    if is_account_command "$1"; then LAUNCH_KIND=fallback SESSION_ID=; return; fi
    if takes_value "$1"; then
      shift
    elif takes_list "$1"; then
      shift
      while [[ -n "${2:-}" && "$2" != -* ]]; do shift; done
    fi
    shift
  done
}

# Sets AUTO_DIRS: ~/.claude first, then each profile dir.
list_config_dirs() {
  local dir
  AUTO_DIRS=("$AUTO_DEFAULT_DIR")
  for dir in "${CLAUDE_PROFILE_ROOT:-$HOME/.claude-profiles}"/*; do
    [[ -d "$dir" && ! -L "$dir" ]] && AUTO_DIRS+=("$dir")
  done
}

# An account move copies a transcript, so the newest copy is the live one.
session_dir() {
  local uuid='^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$'
  [[ "$1" =~ $uuid ]] && newest_dir_with '*' "$1.jsonl"
}

# Claude names a project dir after its path and cuts long names to 200 characters plus a hash.
continue_dir() {
  local cwd key
  cwd=$(pwd -P)
  key=${cwd//[^a-zA-Z0-9]/-}
  (( ${#key} > 200 )) && key="${key:0:200}-*"
  newest_dir_with "$key" '*.jsonl'
}

# newest_dir_with <project glob> <file glob>: the config dir holding the newest match.
newest_dir_with() {
  local IFS= dir file newest= found=
  for dir in "${AUTO_DIRS[@]}"; do
    for file in "$dir"/projects/$1/$2; do
      [[ -f "$file" && "${file##*/}" != agent-* && "$file" -nt "$newest" ]] || continue
      newest=$file found=$dir
    done
  done
  printf '%s\n' "$found"
}

# add_file <name> <path>: hands jq a file's text, or "" when it cannot be read.
add_file() {
  if [[ -f "$2" && -r "$2" ]]; then JQ_ARGS+=(--rawfile "$1" "$2"); else JQ_ARGS+=(--arg "$1" ""); fi
}

pick_dir() {
  local i dir state keychain=false
  [[ "$OSTYPE" == darwin* ]] && keychain=true
  JQ_ARGS=(--arg cwd "$(pwd -P)" --argjson count "${#AUTO_DIRS[@]}" --argjson keychain "$keychain")
  add_file config "${AGENT_CHAT_HOME:-$HOME/.agent-chat}/config.json"
  for (( i = 0; i < ${#AUTO_DIRS[@]}; i++ )); do
    dir=${AUTO_DIRS[i]} state="${AUTO_DIRS[i]}/.claude.json"
    # With CLAUDE_CONFIG_DIR unset, claude keeps the default account's state beside ~/.claude.
    (( i == 0 )) && state="$HOME/.claude.json"
    JQ_ARGS+=(--arg "dir$i" "$dir")
    add_file "state$i" "$state"
    add_file "login$i" "$dir/.credentials.json"
    add_file "usage$i" "$dir/status-cache/sessions/usage-poll.json"
  done
  bounded_line jq -nr "${JQ_ARGS[@]}" -f "$AUTO_ACCOUNT_LIB/pick-account.jq"
}

# Prints a command's first line, or kills the command after a second without one.
# macOS has no `timeout`, and bash 3.2 does not set $! for a process substitution,
# so the command's own shell reports the pid.
bounded_line() {
  local pid= line=
  {
    IFS= read -r -t 1 pid && IFS= read -r -t 1 line || { [[ -n "$pid" ]] && kill -9 "$pid"; }
  } < <(exec sh -c 'echo "$$"; exec "$@"' sh "$@")
  printf '%s\n' "$line"
}

auto_config_dir() {
  local dir=
  classify_launch "$@"
  list_config_dirs
  case "$LAUNCH_KIND" in
    continue) dir=$(continue_dir) ;;
    *) dir=$(session_dir "$SESSION_ID") ;;
  esac
  # A --session-id with no transcript names a new session, so it still gets a pick.
  [[ -z "$dir" && "$LAUNCH_KIND" == pick ]] && dir=$(pick_dir)
  [[ "$dir" == "$AUTO_DEFAULT_DIR" ]] || printf '%s\n' "$dir"
}
