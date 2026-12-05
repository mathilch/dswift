from gogoproto import gogo_pb2 as _gogo_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class SigCountMessage(_message.Message):
    __slots__ = ("block_response",)
    BLOCK_RESPONSE_FIELD_NUMBER: _ClassVar[int]
    block_response: SigCountBlockResponse
    def __init__(self, block_response: _Optional[_Union[SigCountBlockResponse, _Mapping]] = ...) -> None: ...

class SigCountBlockResponse(_message.Message):
    __slots__ = ("block", "ext_commit")
    BLOCK_FIELD_NUMBER: _ClassVar[int]
    EXT_COMMIT_FIELD_NUMBER: _ClassVar[int]
    block: SigCountBlock
    ext_commit: SigCountExtendedCommit
    def __init__(self, block: _Optional[_Union[SigCountBlock, _Mapping]] = ..., ext_commit: _Optional[_Union[SigCountExtendedCommit, _Mapping]] = ...) -> None: ...

class SigCountBlock(_message.Message):
    __slots__ = ("last_commit",)
    LAST_COMMIT_FIELD_NUMBER: _ClassVar[int]
    last_commit: SigCountCommit
    def __init__(self, last_commit: _Optional[_Union[SigCountCommit, _Mapping]] = ...) -> None: ...

class SigCountCommit(_message.Message):
    __slots__ = ("signatures",)
    SIGNATURES_FIELD_NUMBER: _ClassVar[int]
    signatures: _containers.RepeatedScalarFieldContainer[bytes]
    def __init__(self, signatures: _Optional[_Iterable[bytes]] = ...) -> None: ...

class SigCountExtendedCommit(_message.Message):
    __slots__ = ("extended_signatures",)
    EXTENDED_SIGNATURES_FIELD_NUMBER: _ClassVar[int]
    extended_signatures: _containers.RepeatedScalarFieldContainer[bytes]
    def __init__(self, extended_signatures: _Optional[_Iterable[bytes]] = ...) -> None: ...
