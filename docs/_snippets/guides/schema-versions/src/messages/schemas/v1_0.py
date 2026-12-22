import awere_sdk as sdk


@sdk.schema(id="bob.messages.notice", version="1.0")
class Notice(sdk.Struct):
    text: str
