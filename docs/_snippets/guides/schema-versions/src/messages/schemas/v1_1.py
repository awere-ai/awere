import awere_sdk as sdk


@sdk.schema(id="bob.messages.notice", version="1.1")
class Notice(sdk.Struct):
    text: str
    urgent: bool = False
