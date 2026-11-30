# X API notes

## Fields to request

Pass arrays, not comma strings. Use these for list posts, search, user posts, and posts by ids:

```json
{
  "expansions": ["author_id", "referenced_posts", "entities.mentions.username"],
  "post.fields": ["created_at", "text", "note_post", "entities", "public_metrics"],
  "user.fields": ["username", "name"]
}
```

Send all three expansions. In one stage test on 2026-11-29, a search without `referenced_posts` and `entities.mentions.username` (and with `max_results` 10 instead of 20) returned the same posts with no `entities` and no `note_post`. The `referenced_tweets` field comes back without being requested. There is no expansion for a quoted post's author, and some are missing from `includes.users`; the backfill covers them. Request `article` only in a backfill call for one post that is an X Article; its plain text is long.

## Reading responses

Old and new names both appear. Read whichever is present:

| New | Old |
|---|---|
| `note_post` | `note_tweet` |
| `referenced_posts` | `referenced_tweets` |
| `includes.posts` | `includes.tweets` |
| `repost_count` | `retweet_count` |
| `edit_history_post_ids` | `edit_history_tweet_ids` |

- Full text is `note_post.text` (or `note_tweet.text`) when present, else `text`.
- Match `author_id` to `includes.users` for name and handle. A post with no handle there is not linked; backfill it or leave it out.
- `referenced_posts[].type` is `reposted` (or `retweeted`), `quoted`, or `replied_to`. A repost's own text is truncated; read the original from `includes.posts`.
- Missing metrics count as 0.
- `created_at` is UTC.

## Limits

- `max_results`: user posts 5 to 100; list posts unknown, assume up to 100; search 10 to 500; posts by ids 1 to 100 `ids`; users by usernames up to 100 `usernames`, without `@`.
- Search takes `query`, not `q`. Use only one of `start_time` or `since_id`, and only one of `end_time` or `until_id`.
- `start_time` must be ISO 8601 UTC and before `end_time`.
- User posts need the numeric user id, not the handle.

These ranges, except list posts, were read from another bot's schema on 2026-11-28. The parameter list you see now wins.

## Errors

| Response | Do |
|---|---|
| 400 | Fix the parameters once. Never resend the same call. |
| 401, or `client-forbidden`, `client-not-enrolled`, `user-not-enrolled` | Stop that source and report that the owner must fix the Team MCP connection. For search, follow step 4 of the skill first. |
| 403 naming a scope or endpoint | Skip that source and report that the connection lacks access to it. For search, follow step 4 of the skill first. |
| 429 | When `x-rate-limit-reset` is at most 60 seconds away, wait with `sleep`, then retry once. Otherwise skip that source. |
| 5xx | Retry once. Then use what you have and say where it stopped. |
| 200 with `errors[]` | Use `data` and skip the ids listed in `errors`. |
| Empty page with `meta.next_token` | Keep paging. |
| `truncated: true` | See Budget in the skill body. |
