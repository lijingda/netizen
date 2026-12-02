from netizen_cli.bindings import BindingStore, ThreadBinding


def scope_bindings(store: BindingStore, scope_key: str) -> list[ThreadBinding]:
    with store._lock:
        ids = store._connection.execute(
            "SELECT binding_id FROM bindings WHERE scope_key=? "
            "ORDER BY ever_activated DESC, activated_at DESC, created_at DESC", (scope_key,),
        )
        return [store.get(row[0]) for row in ids]
