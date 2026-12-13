# SEED 狀態、伏筆與決策追蹤

## 正式狀態

```yaml
chapter_id: "C001"
version: "v1"
status: "draft"        # candidate / draft / canon / branch / retired
world_facts: []
characters: []
active_conflicts: []
revealed_secrets: []
open_threads: []
threads: []
forbidden_changes: []
author_decisions_needed: []
quality_metrics:
  setting_conflicts: 0
  motivation_breaks: 0
  situation_changed: false
  new_question: false
  foreshadow_health: ""
  author_revision: ""
```

## 伏筆

```yaml
threads:
  - id: "T001"
    name: ""
    first_seen: "C003"
    status: "open"        # open / paid / abandoned / branch
    payoff_planned: "C012"
    payoff_chapter: ""
    related_characters: []
    notes: ""
```

新伏筆必須有 `first_seen`。回收時把 `status` 改為 `paid` 並記錄 `payoff_chapter`。作者放棄時標記 `abandoned`，不得刪除。分支草稿標記 `branch`，不得寫入主線。

## 作者決策隊列

```yaml
author_decisions_needed:
  - id: "D001"
    question: ""
    options:
      - option: ""
        consequence: ""
      - option: ""
        consequence: ""
    affected_chapters: []
    deadline_chapter: ""
    if_undecided: "pause"   # pause / keep_ambiguous / use_default
    default_option: ""
    author_decision: ""
```

`question` 必須具體。涉及倫理紅線、角色死亡、人格刪除、意識上傳或結局方向時，`if_undecided` 必須設為 `pause`。

## 時間線

```yaml
timeline:
  - event_id: "E001"
    chapter_id: "C001"
    story_time: ""        # 故事內時間，未知寫 unknown，不得猜測
    location: ""
    characters: []
    summary: ""
    status: "candidate"   # candidate / canon / branch / retired
```

同一角色在重疊時間出現在兩地、交通時間不可能、秘密揭露早於取得資訊，皆列第一級矛盾。

## 一致性約束（驗證器強制）

- `open_threads` 是衍生索引，必須與 `threads` 中 `status: open` 的 ID 完全一致；不一致即致命錯誤。
- `payoff_chapter` 不得早於 `first_seen`；`open` 伏筆不得已有 `payoff_chapter`。
- canon 狀態不得混入 `candidate`／`branch` 的 world_facts 或 timeline 事件；canon 事實須 `confirmed_by_author: true`。
- 已死角色出場須標 `actions[].mode` 為 `flashback`／`dream`／`memory`／`recording`／`message`（或舊格式 `flashback: true`），否則視為死者行動。
- 決策 `if_undecided: use_default` 必須同時給 `default_option`；紅線決策必須 `pause`。
- 型別錯誤（清單欄位不是清單、指標不是數字等）一律回報 FATAL，驗證器不得崩潰。

## 時間線交通檢查（v2.2）

事件可加數值欄位 `story_minutes`（故事紀元起算分鐘）與 `duration_minutes`；狀態頂層加交通表：

```yaml
travel_minutes:
  "彰化|台北": 120   # 對稱，A|B 與 B|A 等價
timeline:
  - event_id: "E001"
    story_time: "第一日 08:00"
    story_minutes: 480
    duration_minutes: 30
    location: "彰化"
    characters: ["主角"]
```

驗證器檢查：同一角色時間重疊卻在兩地＝致命；移動間隔小於交通時間＝致命；交通時間未知＝警告（不猜測）。沒有 `story_minutes` 的事件不參與交通檢查。
