# Prints the config dir of the logged-in account with the lowest fresh seven_day use,
# preferring accounts that trust the current directory.
# Prints nothing when no account qualifies. Account 0 is ~/.claude.

def MAX_AGE_SECONDS: 900;
def CLOCK_SKEW_SECONDS: 60;
def DEFAULT_CEILING_PCT: 90;
# The default account bills overage past its limits, so it stops being a candidate early.
def OVERAGE_CEILING_PCT: 80;

def object: if type == "object" then . else {} end;
def document: if . == "" then {} else fromjson | object end;
def document_or_empty: try document catch {};
def text: if type == "string" and . != "" then . else null end;

def identity:
  (.oauthAccount | object) as $account
  | ($account.accountUuid | text) as $user
  | ($account.organizationUuid | text) as $org
  | if $user and $org then "\($user)/\($org)" else null end;

# On macOS the login is in the Keychain, so there a missing file says nothing.
def logged_in($keychain):
  if . == "" then $keychain
  else (document_or_empty.claudeAiOauth | object) as $login
    | (now * 1000) as $now
    | ($login.accessToken | text) != null
      and (if ($login.refreshToken | text) == null then $login.expiresAt > $now
           else $login.refreshTokenExpiresAt == null or $login.refreshTokenExpiresAt > $now end)
  end;

def used_pct: object | (.used_percentage // .used_pct) | numbers | select(. >= 0);

# A window the poller left out has not started. seven_day must be present.
def fresh_reading:
  document_or_empty
  | (now - (.written_at | numbers)) as $age
  | select($age <= MAX_AGE_SECONDS and $age >= -CLOCK_SKEW_SECONDS)
  | (.rate_limits | object) as $windows
  | {
      age: $age,
      seven_day: ($windows.seven_day | used_pct),
      five_hour: (if $windows.five_hour == null then 0 else $windows.five_hour | used_pct end)
    };

def trusts($cwd):
  (.projects | object) as $projects
  | [$cwd | recurse(if . == "" then empty else sub("/[^/]*$"; "") end)]
  | any(.[]; $projects[if . == "" then "/" else . end] | object | .hasTrustDialogAccepted == true);

def rotation:
  (document.accountRotation | object)
  | {
      ceiling: (.ceilingPct | if type == "number" and . > 0 and . <= 100 then . else DEFAULT_CEILING_PCT end),
      exclude: (.exclude | if type == "array" then . else [] end)
    };

def excluded($names): .name as $name | .dir as $dir | any($names[]; . == $name or . == $dir);

# One candidate per login: its freshest reading, under its first usable dir, trusting dirs first.
def candidate($rotation):
  (if any(.[]; .index == 0) then [$rotation.ceiling, OVERAGE_CEILING_PCT] | min
   else $rotation.ceiling end) as $ceiling
  | (map(.reading | values) | min_by(.age)) as $reading
  | (map(select(.logged_in and (excluded($rotation.exclude) | not))) | sort_by(.trusted | not) | first) as $account
  | select($account != null and $reading != null)
  | select($reading.seven_day < $ceiling and $reading.five_hour < $ceiling)
  | $account + { seven_day: $reading.seven_day, five_hour: $reading.five_hour };

# The default account may spare the person a trust prompt even past a lower ceiling or an
# exclusion, but never at the price of overage in either window.
def default_without_overage($ceiling):
  map(select(any(.[]; .index == 0)))
  | first
  | values
  | (map(.reading | values) | min_by(.age) | values) as $reading
  | select($reading.seven_day < OVERAGE_CEILING_PCT and $reading.five_hour < $ceiling)
  | .[]
  | select(.index == 0 and .logged_in and .trusted);

$ARGS.named as $in
| ($in.config | rotation) as $rotation
| ($in.state0 | document) as $default_must_parse
| [ range($in.count) as $i
    | ($in["state\($i)"] | document_or_empty) as $state
    | $in["dir\($i)"] as $dir
    | {
        index: $i,
        dir: $dir,
        name: (if $i == 0 then "default" else $dir | sub(".*/"; "") end),
        identity: ($state | identity),
        trusted: ($state | trusts($in.cwd)),
        logged_in: ($in["login\($i)"] | logged_in($in.keychain)),
        reading: ([$in["usage\($i)"] | fresh_reading] | first)
      }
    | select(.identity != null) ]
| group_by(.identity) as $logins
| ($logins | map(candidate($rotation)) | sort_by([.seven_day, .five_hour, .name])) as $ranked
| select($ranked != [])
| first(
    ($ranked[] | select(.trusted)),
    ($logins | default_without_overage($rotation.ceiling)),
    $ranked[0]
  )
| .dir
