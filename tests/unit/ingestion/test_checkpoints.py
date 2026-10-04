async def test_checkpoint_round_trip(tmp_path) -> None:
    from know_your_project.ingestion.checkpoints import SqliteCheckpointStore

    store = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await store.initialize()
    assert await store.get("p", "r", "main") is None
    await store.set("p", "r", "main", "a" * 40)
    assert await store.get("p", "r", "main") == "a" * 40


async def test_failures_count_attempts_and_stop_being_retryable(tmp_path) -> None:
    from know_your_project.ingestion.checkpoints import SqliteCheckpointStore

    store = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await store.initialize()
    for expected in (1, 2, 3):
        assert await store.set_failed("p", "r", "main", "a", True) == expected
    assert await store.retryable_failures("p", "r", "main", max_attempts=3) == frozenset()
    assert await store.retryable_failures("p", "r", "main", max_attempts=4) == {"a"}
    assert await store.set_failed("p", "r", "main", "a", False) == 0
    assert await store.list_failed("p", "r", "main") == frozenset()


async def test_failures_table_from_before_attempt_counting_is_upgraded(tmp_path) -> None:
    """The first release of the failures table had no attempts column; a
    database created then must keep working and count those rows as one
    attempt already made."""
    import aiosqlite

    from know_your_project.ingestion.checkpoints import SqliteCheckpointStore

    path = str(tmp_path / "state.db")
    async with aiosqlite.connect(path) as db:
        await db.execute("""
          CREATE TABLE artifact_failures (
            project TEXT NOT NULL, repository TEXT NOT NULL, ref TEXT NOT NULL,
            artifact_id TEXT NOT NULL,
            PRIMARY KEY(project, repository, ref, artifact_id))
        """)
        await db.execute("INSERT INTO artifact_failures VALUES('p','r','main','a')")
        await db.commit()

    store = SqliteCheckpointStore(path)
    await store.initialize()
    assert await store.retryable_failures("p", "r", "main", max_attempts=2) == {"a"}
    assert await store.set_failed("p", "r", "main", "a", True) == 2


async def test_converted_attachment_cache_roundtrip(tmp_path) -> None:
    from know_your_project.ingestion.checkpoints import SqliteCheckpointStore

    store = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await store.initialize()
    assert await store.get_converted_attachment("p", "abc") is None
    await store.set_converted_attachment("p", "abc", "Login button")
    assert await store.get_converted_attachment("p", "abc") == "Login button"
    # Per project, and a later write replaces the earlier one.
    assert await store.get_converted_attachment("other", "abc") is None
    await store.set_converted_attachment("p", "abc", "Changed")
    assert await store.get_converted_attachment("p", "abc") == "Changed"
