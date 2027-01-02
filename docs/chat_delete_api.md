# Chat: deleting messages and conversations

| What | Method and endpoint |
|---|---|
| Delete one message for me | `DELETE /api/chat/messages/{message_id}?scope=me` |
| Delete one message for everyone | `DELETE /api/chat/messages/{message_id}` (or `?scope=everyone`) |
| Delete many messages | `POST /api/chat/messages/bulk-delete` |
| Delete one conversation for me | `DELETE /api/chat/conversations/{conversation_id}` |
| Delete many conversations for me | `POST /api/chat/conversations/bulk-delete` |
| Clear the whole chat for me | `POST /api/chat/conversations/{conversation_id}/clear` |

Requests that the app already sends (no `scope`) work and answer as before.

**Headers, every request:** `Authorization: Bearer <access_token>`.
`POST` requests with a body also need `Content-Type: application/json`. The `DELETE` requests have no body.

**Who may do what**

| | For me | For everyone |
|---|---|---|
| Which messages | any message in a chat you are in | only messages you sent |
| Who stops seeing it | only you | all participants; they see "This message was deleted" |
| Own and other people's messages selected together | allowed | `403`, nothing is deleted |
| You are not in the chat (or left it) | `403` | `403` |

There is no time limit on deleting for everyone. Neither action can be undone in the app.

## Delete one message for me

`DELETE /api/chat/messages/501?scope=me`

`200`

```json
{ "message": "Message deleted for you" }
```

- The message disappears from your chat, chat list preview, unread count, media, links, pins, stars and chat export.
- If you starred it, the star is removed.
- A reply to it stays; you get that reply with `reply_to: null`.
- It also removes a "This message was deleted" placeholder from your chat.
- Sending it again gives the same answer.

## Delete one message for everyone

`DELETE /api/chat/messages/501`

`200`

```json
{ "message": "Message deleted" }
```

Every participant then gets the message with `"is_deleted": true` and `"content": "This message was deleted"`, without media.
Sending it again gives the same answer and no second live event.

## Delete many messages

`POST /api/chat/messages/bulk-delete`

| Field | Type | |
|---|---|---|
| `chat_id` | integer | required, the conversation id |
| `message_ids` | list of integers | required, 1 to 500 |
| `scope` | `"me"` or `"everyone"` | optional, **send it to get a result per message** |

```json
{ "chat_id": 12, "message_ids": [501, 502, 999999], "scope": "everyone" }
```

`200`, also when some messages failed: check `success` and `results`.

```json
{
  "success": false,
  "message": "Some messages could not be deleted",
  "chat_id": 12,
  "scope": "everyone",
  "deleted_count": 1,
  "deleted_message_ids": [501],
  "failed_count": 1,
  "results": [
    { "message_id": 501, "success": true, "status": "deleted", "message": "Message deleted" },
    { "message_id": 502, "success": true, "status": "already_deleted", "message": "Message was already deleted" },
    { "message_id": 999999, "success": false, "status": "not_found", "message": "Message not found in this chat" }
  ]
}
```

| `status` | Meaning |
|---|---|
| `deleted` | deleted by this request |
| `already_deleted` | was deleted before; counts as success, not in `deleted_count` |
| `not_found` | no such message in this chat |

An id sent twice is handled once. When all went well, `success` is `true` and `message` is `"Messages deleted successfully"`.

**Someone else's message in the selection, with `scope: "everyone"`:** `403`, and nothing is deleted. Send the same ids with `scope: "me"`.

```json
{ "message": "This selection has other people's messages. You can only delete it for yourself" }
```

**Without `scope`** (as before): deletes your own messages for everyone, all or nothing. One wrong id fails the whole request
(`404` unknown message, `403` someone else's message).

```json
{ "success": true, "message": "Messages deleted successfully", "chat_id": 12, "deleted_count": 2, "deleted_message_ids": [501, 502] }
```

## Delete one conversation

`DELETE /api/chat/conversations/12`

`200`

```json
{ "message": "Conversation deleted" }
```

- **1:1 chat:** hidden from your list only. The other person keeps the chat and its history. If a new message arrives,
  the chat comes back for you with only the new messages. Once both people deleted it, it is removed from the server.
- **Group chat:** hidden from your list only. You stay a member with the same role, the history stays readable, and the
  others notice nothing. The next new message (from anyone, you too) brings the group back with its whole history.
  Until then you can find it by search: `GET /api/chat/conversations?q=<group or member name>`.
  The group is never deleted, also not when every member deleted it.
- **Leaving a group** is a separate request: `POST /api/chat/conversations/{conversation_id}/leave`.

## Delete many conversations

`POST /api/chat/conversations/bulk-delete`

`conversation_ids`: list of integers, required, 1 to 100. Each one is handled exactly like the single delete above, **so groups are only hidden, you leave none of them**.

```json
{ "conversation_ids": [12, 15, 40, 999999] }
```

`200`, also when some failed:

```json
{
  "success": false,
  "message": "Some conversations could not be deleted",
  "deleted_count": 2,
  "deleted_conversation_ids": [12, 15],
  "failed_count": 2,
  "results": [
    { "conversation_id": 12, "success": true, "status": "deleted", "message": "Conversation deleted" },
    { "conversation_id": 15, "success": true, "status": "deleted", "message": "Conversation deleted" },
    { "conversation_id": 40, "success": false, "status": "forbidden", "message": "You're not a participant in this conversation" },
    { "conversation_id": 999999, "success": false, "status": "not_found", "message": "Conversation not found" }
  ]
}
```

## Clear the whole chat

`POST /api/chat/conversations/12/clear`

Removes all messages from **your** view: history, links, Media tab, pins, stars, unread count and export. The others keep
everything, the chat stays in your list, and you stay in the group. Without a body everything is cleared. Optional body:

| Field | Type | |
|---|---|---|
| `scope` | `"messages"` or `"messages_and_media"` | default `messages_and_media`; `messages` keeps photos and videos in the Media tab |
| `clear_starred` | true / false | with a body, starred messages stay unless this is `true` |

`200`

```json
{
  "message": "Chat history cleared",
  "conversation_id": 12,
  "scope": "messages_and_media",
  "clear_starred": true,
  "cleared_count": 48,
  "media_kept_in_media_tab": false,
  "starred_cleared_count": 2,
  "starred_kept_count": 0,
  "cleared_before_message_id": 731,
  "conversation_kept": true
}
```

Errors: `400` unknown `scope`, `401` no or invalid token, `403` `"You are not a participant in this conversation"` (also for
an unknown conversation id). Your other devices get the live event `conversation_history_cleared`.

## Errors

Every error is `{ "message": "..." }`.

| Code | When | Example `message` |
|---|---|---|
| `400` | empty or too long list, an id that is not a number, unknown `scope` | text of the first wrong field |
| `401` | no access token, or an invalid one | |
| `403` | you are not in the chat | `You're not a participant in this conversation` |
| `403` | single delete for everyone of someone else's message | `You can only delete your own messages` |
| `404` | single delete, unknown message / conversation | `Message not found` / `Conversation not found` |

In the bulk requests with results, a wrong id is reported in `results`. Only a wrong `chat_id` fails the whole request (`403`).

## Live events (chat WebSocket, `/api/chat/ws`)

| Event | Sent to |
|---|---|
| `message_deleted` | every participant, the sender's own devices included |
| `messages_bulk_deleted` | every participant, the sender's own devices included |
| `messages_deleted_for_me` (new) | only your own devices |

```json
{ "type": "message_deleted", "conversation_id": 12, "message_id": 501 }
```
```json
{ "type": "messages_bulk_deleted", "conversation_id": 12, "message_ids": [501, 502] }
```
```json
{ "type": "messages_deleted_for_me", "conversation_id": 12, "message_ids": [501] }
```

Deleting a conversation sends no live event.
