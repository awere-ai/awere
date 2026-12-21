import awere_sdk as sdk


@sdk.schema
class Config(sdk.Struct):
    fetch: bool = False
