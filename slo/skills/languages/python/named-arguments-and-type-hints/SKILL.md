---
name: named-arguments-and-type-hints
description: 'Python: Always pass keyword arguments and use explicit type hints.'
when_to_use: For Python projects only. Apply on every method/function definition and every call site.
  Non-negotiable.
group: languages
kind: skill
source_prompt: named-arguments-and-type-hints.md
rules:
  - id: keyword-only-signatures
    text: 'Every project function/method with 2 or more parameters is keyword-only, so every call into project code passes them by keyword (KW001 exemptions excepted: dunders other than `__init__`, `test_*` under `tests/`, `allow_decorator` and project `allow` entries).'
    enforced_by: [KW001, pyright-strict]
  - id: third-party-calls-named
    text: 'Calls into third-party code with 2 or more arguments pass them by keyword where the callee accepts keywords.'
    enforced_by: []   # reviewer judgment; KW001 checks project definitions only
  - id: named-boolean-arguments
    text: 'Parameters typed `bool` or defaulting to `True`/`False` are keyword-only, and no call passes a `True`/`False` literal positionally (ruff FBT exemptions excepted: operator dunders, setters, `@override`, value calls such as `setattr` and `dict.get`).'
    enforced_by: [ruff:FBT001, ruff:FBT002, ruff:FBT003]
  - id: boolean-variables-named
    text: 'A boolean variable passed to third-party code is passed by keyword.'
    enforced_by: []   # reviewer judgment; FBT003 sees only True/False literals
  - id: explicit-annotations
    text: 'Every function and method has a type hint on every parameter except `self`/`cls` (including `*args` and `**kwargs`) and a return type.'
    enforced_by: [ruff:ANN001, ruff:ANN002, ruff:ANN003, ruff:ANN201, ruff:ANN202, ruff:ANN204, ruff:ANN205, ruff:ANN206]
  - id: explicit-optional
    text: '`Optional[T] = None` is used for nullable parameters, never a bare `= None`.'
    enforced_by: [ruff:RUF013]
  - id: specific-container-types
    text: 'Container types are specific (`list[str]`, not `list`).'
    enforced_by: [pyright-strict]
  - id: truthful-return-types
    text: 'Return types are honest: every code path returns the declared type.'
    enforced_by: [pyright-strict]
  - id: local-variable-hints
    text: 'Local variable type hints are used where they aid clarity.'
    enforced_by: []   # reviewer judgment
---

# Named Arguments and Type Hints

## Skill summary

- **Name:** `named-arguments-and-type-hints`
- **Description:** Always pass keyword arguments and use explicit type hints.
- **When to use:** Apply on every method/function definition and every call site. Non-negotiable.
- **Group:** `languages`
- **Kind:** `skill`
- **Source prompt:** `named-arguments-and-type-hints.md`

## Examples

- The user asks for help with: Always pass keyword arguments and use explicit type hints.
- Apply on every method/function definition and every call site. Non-negotiable.

## Guidance

**Applicability:** Python only; framework-specific sections apply only when that stack is in the project. Load `skills/languages/python/python-conventions/SKILL.md` and `skills/engineering/engineering-testing/SKILL.md` for shared obligations and test-category selection.

**Verifier:** rules in this skill's `enforced_by` metadata with a verifier code (such as `KW001`) are checked by `slo-python-verifier verify <changed .py files>`. If the command is missing, install it with `slo install slo-python-verifier`. When the workflow runs it and what a result means: [Python verifier gate](../../../orchestration/workflows/code-test-review.md#python-verifier-gate).

All function calls and method signatures must use **named arguments** and **explicit type hints** to enforce maximum clarity. This is a mandatory convention — not a suggestion.

---

## 1. Named Arguments at Call Sites

Every function call with more than one argument must use named arguments (keyword arguments). This makes code self-documenting and eliminates ambiguity about parameter order.

### Rules

| Rule | Detail |
|---|---|
| **Single argument** | Positional is acceptable if the meaning is obvious (e.g., `len(items)`, `str(value)`) |
| **Two or more arguments** | Always use named arguments |
| **Boolean arguments** | Always named, regardless of count — `do_thing(verbose=True)`, never `do_thing(True)` |
| **Default arguments** | Still name them when overriding — `search(query="AI", limit=5)`, never `search("AI", 5)` |

### Examples

```python
# --- Bad: positional arguments ---

results = await DocumentService.search_by_query(
    "AI imaging", db_session, 10, 0.5
)

article = PubMedArticleDAO("Title", "Abstract", ["Author A"], "Nature", 2024)

await cls._persist_articles(articles, mock_client)


# --- Good: named arguments ---

results = await DocumentService.search_by_query(
    query="AI imaging",
    db_session=db_session,
    limit=10,
    max_distance=0.5,
)

article = PubMedArticleDAO(
    title="Title",
    abstract="Abstract",
    authors=["Author A"],
    journal="Nature",
    year=2024,
)

await cls._persist_articles(articles=articles, dbos_client=mock_client)
```

### Why

- **Readability** — the call site documents itself. A reader doesn't need to look up the function signature to understand what each argument means.
- **Refactoring safety** — parameter order can change without breaking call sites.
- **Prevents bugs** — positional arguments with the same type (e.g., two strings, two ints) can be accidentally swapped. Named arguments make this impossible.

---

## 2. Type Hints on Every Signature

Every function, method, and variable assignment of significance must have explicit type hints. This applies to parameters, return types, and local variables that hold non-trivial values.

### Rules

| Rule | Detail |
|---|---|
| **Function parameters** | Every parameter must have a type hint |
| **Return types** | Every function and method must declare its return type |
| **Local variables** | Type-hint when the type isn't obvious from the right-hand side, or when it aids readability |
| **Optional types** | Use `Optional[T]` with a default of `None` — never leave `None` defaults untyped |
| **Container types** | Be specific — `list[PubMedArticleDAO]`, not `list`. `Dict[str, Any]`, not `dict` |
| **Class attributes** | Type-hint in `__init__` or as class-level annotations |

### Examples

```python
# --- Bad: missing or vague type hints ---

async def search(query, limit=10, max_distance=None):
    results = await service.find(query)
    return results

def _build_article(pmid="12345", title="Sample"):
    return PubMedArticleDAO(pmid=pmid, title=title)


# --- Good: explicit type hints ---

async def search(
    query: str,
    limit: int = 10,
    max_distance: Optional[float] = None,
) -> List[LocalSearchResultDAO]:
    results: List[LocalSearchResultDAO] = await service.find(query=query)
    return results

def _build_article(
    pmid: str = "12345",
    title: str = "Sample",
) -> PubMedArticleDAO:
    return PubMedArticleDAO(pmid=pmid, title=title)
```

### Return type consistency

Return types must be truthful. If a function claims to return `list[PubMedArticleDAO]`, it must return that type on **every code path** — including error paths and empty-result paths.

```python
# --- Bad: return type lies ---

async def invoke(cls, query: str) -> list[PubMedArticleDAO]:
    try:
        ...
        return articles
    except Exception as e:
        return f"An error occurred: {str(e)}"  # str != list[PubMedArticleDAO]


# --- Good: return type is honest ---

async def invoke(cls, query: str) -> list[PubMedArticleDAO]:
    try:
        ...
        return articles
    except Exception as e:
        log_error(msg="An error occurred", error=str(e))
        return []  # matches declared return type
```

---

## 3. Variable Type Hints for Clarity

Use type hints on local variables when the assignment isn't self-explanatory or when it aids code navigation.

```python
# Helpful — clarifies the expected type from an async call
documents: List[Document] = await DocumentService.search_by_query(
    query=query,
    db_session=db_session,
    limit=limit,
)

# Helpful — makes the loop variable type explicit
results: List[LocalSearchResultDAO] = [
    LocalSearchResultDAO.from_document(doc) for doc in documents
]

# Not needed — type is obvious from the constructor
schema = LocalSearchSchemaDAO(query="test")
```

---

## 4. Applying to Tests

The same conventions apply in test code. Tests should be as readable as production code.

- What to test and which doubles to use is owned by `skills/coding/test-verification-policy/SKILL.md`: real `async_db_session`, real services, no `MagicMock` / `AsyncMock` for internal code.

```python
# --- Good: named arguments and type hints in tests ---

class TestLocalSearchToolSearch:
    @pytest.mark.asyncio
    async def test_search_returns_matching_document_when_it_is_stored(self, async_db_session: AsyncSession) -> None:
        """A stored document is found by query and mapped to a LocalSearchResultDAO."""
        await DocumentService.build_and_create(
            db_session=async_db_session,
            title="AI in Radiology",
            summary="Deep learning",
        )

        results: List[LocalSearchResultDAO] = await LocalSearchTool._search(
            query="AI in Radiology",
            limit=10,
            max_distance=None,
            db_session=async_db_session,
        )

        assert [result.title for result in results] == ["AI in Radiology"]
```

---

## Summary Checklist

Before submitting any code, verify:

- [ ] Every function call with 2+ arguments uses named arguments
- [ ] Every boolean argument is named, even if it's the only argument
- [ ] Every function and method has parameter type hints and a return type
- [ ] `Optional[T] = None` is used for nullable parameters — never bare `= None`
- [ ] Container types are specific (`list[str]`, not `list`)
- [ ] Return types are honest — every code path returns the declared type
- [ ] Local variable type hints are used where they aid clarity
