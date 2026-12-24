#!/usr/bin/env bash
# Block personal data and session links before they reach the public repository.
#
#   check-outgoing.sh [git rev-list args]    commits to check (default: origin/main..HEAD)
#   check-outgoing.sh --commit-msg FILE      the pending commit (used by .githooks/commit-msg)
#
# Every commit is checked on its own: a value that a later commit removes is still pushed.
# Findings name the commit and file but never print the value, because CI logs are public.
#
# Placeholders that pass: 192.168.1.x, 10.0.0.x, documentation ranges such as 192.0.2.x,
# and IBANs with the check digits 00 (DE00...), which no real account has.
#
# Every command substitution is assigned to a variable before use: set -e ignores a failing
# substitution in an argument, which would turn a broken git/sed/grep into a clean result.
set -euo pipefail
export LC_ALL=C

# Removed before matching: version numbers ("==10.x.y.z", version = "10.x.y.z", wheel names
# in uv.lock) and placeholders.
ignored_ip='s/(version"?[[:space:]]*[=:][[:space:]]*"|==)[0-9.]+//g
/^uv\.lock[[:space:]]/s/-[0-9]+(\.[0-9]+)+-(py|cp)[0-9]/-/g
s/(^|[^0-9.])(192\.168\.1|10\.0\.0)\.[0-9]{1,3}/\1/g'
private_ip='(^|[^0-9.])(10\.[0-9]{1,3}\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9]{1,3}\.[0-9]{1,3}($|[^0-9.]|\.($|[^0-9]))'
# An IBAN may follow an escaped \n, \r or \t, as in OCR text inside a string literal.
before_iban='(^|[^A-Za-z0-9]|\\[nrt])'
ignored_iban="s/${before_iban}[A-Z]{2}00/\1placeholder/g"
iban="${before_iban}"'[A-Z]{2}[0-9]{2}([A-Z0-9]{11,30}|( [A-Z0-9]{4}){2,7}( [A-Z0-9]{1,4})?)($|[^A-Za-z0-9])'
diff_opts=(--no-color --no-ext-diff --no-textconv --src-prefix=a/ --dst-prefix=b/)
failed=0

report() {
  echo "check-outgoing: $*" >&2
  failed=1
}

# label, role, address
check_address() {
  [[ $3 == *@users.noreply.github.com ]] && return
  # GitHub itself is the committer of web merges and "Update branch".
  [[ $2 == committer && $3 == noreply@github.com ]] && return
  report "$1: $2 e-mail is not a users.noreply.github.com address"
}

# grep, but "no match" (status 1) is not an error; anything else still aborts.
matching() {
  local status=0
  grep "$@" || status=$?
  [[ $status -eq 1 ]] || return "$status"
}

# label, commit message
check_message() {
  local links bad
  links=$(matching -i 'claude\.ai/code/session' <<<"$2")
  [[ -z $links ]] || report "$1: commit message contains a Claude session link"
  bad=$(matching -i '^[[:space:]]*co-authored-by:' <<<"$2" |
    matching -viE '<([^<>@ ]+@users\.noreply\.github\.com|noreply@anthropic\.com)>[[:space:]]*$')
  [[ -z $bad ]] || report "$1: Co-authored-by trailer without a noreply address"
}

# label, kind, sed script for allowed values, pattern, "file<TAB>added line" list
check_pattern() {
  local files file
  files=$(sed -E "$3" <<<"$5" | matching -E "$4" | cut -f1 | sort -u)
  while read -r file; do
    [[ -z $file ]] || report "$1: $2 in added line of $file"
  done <<<"$files"
}

# label, unified diff
check_diff() {
  local added
  added=$(awk '
    /^diff / { header = 1; next }
    header && /^\+\+\+ / { file = substr($0, 7); next }
    /^@@/ { header = 0; next }
    !header && /^\+/ { print file "\t" substr($0, 2) }
  ' <<<"$2")
  check_pattern "$1" "private IP address" "$ignored_ip" "$private_ip" "$added"
  check_pattern "$1" "IBAN" "$ignored_iban" "$iban" "$added"
}

email_of() {
  git var "$1" | sed -E 's/.*<(.*)>.*/\1/'
}

# log.showSignature would otherwise mix signature output into the values.
commit_log() {
  git log -1 --no-show-signature "$@"
}

if [[ ${1:-} == --commit-msg ]]; then
  label="pending commit"
  author=$(email_of GIT_AUTHOR_IDENT)
  check_address "$label" author "$author"
  committer=$(email_of GIT_COMMITTER_IDENT)
  check_address "$label" committer "$committer"
  # Everything below the scissors line of `git commit -v` is not part of the message.
  message=$(sed '/^# -* >8 -*$/,$d' "$2")
  check_message "$label" "$message"
  # A merge stages everything from the other side; pre-push checks its conflict resolution.
  if ! git rev-parse -q --verify MERGE_HEAD >/dev/null; then
    diff=$(git diff --cached "${diff_opts[@]}")
    check_diff "$label" "$diff"
  fi
else
  [[ $# -gt 0 ]] || set -- origin/main..HEAD
  # An assignment, so that an invalid range aborts instead of checking nothing.
  commits=$(git rev-list "$@")
  for sha in $commits; do
    label="commit ${sha:0:9}"
    author=$(commit_log --format=%ae "$sha")
    check_address "$label" author "$author"
    committer=$(commit_log --format=%ce "$sha")
    check_address "$label" committer "$committer"
    message=$(commit_log --format=%B "$sha")
    check_message "$label" "$message"
    # remerge: for merge commits, only what differs from the automatic merge.
    diff=$(commit_log -p --format= --diff-merges=remerge "${diff_opts[@]}" "$sha")
    check_diff "$label" "$diff"
  done
fi

exit "$failed"
