# GroupMe Digest

Reads recent messages from your GroupMe groups and has Claude summarize them: what was discussed, what needs your reply, and any dates, deadlines or money mentioned.

It uses GroupMe's official API with an access token. Your GroupMe password is never needed or stored.

## Setup (one time)

1. **GroupMe token:** sign in at <https://dev.groupme.com> and click **Access Token** (top right). Copy it.
2. **Claude key:** run `ant auth login`, or create an API key at <https://platform.claude.com>.
3. Copy `groupme_digest/.env.example` to `groupme_digest/.env` and paste both in. `.env` is git-ignored.
4. Install the one dependency: `pip install anthropic`

## Use

```bash
python -m groupme_digest.digest --list-groups      # see your groups and their IDs
python -m groupme_digest.digest                    # summarize the last 24 hours
python -m groupme_digest.digest --hours 72         # look back 3 days
python -m groupme_digest.digest --group 12345678   # one group only (repeatable)
python -m groupme_digest.digest --raw              # show the messages, no Claude call
python -m groupme_digest.digest --post             # also post the summary to GroupMe
```

### Getting the summary in GroupMe (`--post`)

1. Make a private group with just yourself, if you'd like the summary somewhere quiet.
2. At <https://dev.groupme.com/bots>, create a bot in that group and copy its **Bot ID**.
3. Put it in `.env` as `GROUPME_BOT_ID`.

Long summaries are split into several messages (GroupMe allows 1,000 characters per message).

### Run it every day

On a Mac or Linux machine, `crontab -e` and add a line like:

```
0 7 * * * cd /path/to/Treasurer && python3 -m groupme_digest.digest --post
```

## Privacy

Messages from the groups you include are sent to the Claude API to be summarized. Use `GROUPME_GROUPS` or `--group` to leave out any group you'd rather not send.
