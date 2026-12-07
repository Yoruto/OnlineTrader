"""Direct Workbench command wire protocol & client targeting Owner ControlServer."""

from uuid import uuid4

from online_trader.domain.values import identifier
from online_trader.errors import TraderError
from online_trader.runtime.control_server import WORKBENCH_OPERATIONS, WORKBENCH_PROTOCOL
from online_trader.transport.named_pipe import CancellablePipeClient


WORKBENCH_ACTOR = 'workbench-user'


def validate_workbench_wire(message):
    if type(message) is not dict or message.get('protocol') != WORKBENCH_PROTOCOL:
        raise TraderError('E_SCHEMA', 'Invalid Runtime Workbench command frame')
    identifier(message.get('request_id'))
    if message.keys() == {'protocol', 'request_id', 'result'}:
        return
    if message.keys() == {'protocol', 'request_id', 'error'}:
        if type(message['error']) is not dict or type(message['error'].get('code')) is not str:
            raise TraderError('E_SCHEMA', 'Invalid Runtime Workbench command error')
        return
    if message.keys() != {'protocol', 'request_id', 'operation', 'body'}:
        raise TraderError('E_SCHEMA', 'Invalid Runtime Workbench command request')
    if message['operation'] not in ('submit', 'receipt', 'preview-config') or type(message['body']) is not dict:
        raise TraderError('E_SCHEMA', 'Unknown Runtime Workbench command operation')


class RuntimeWorkbenchClient(CancellablePipeClient):
    """Direct Workbench command client connecting to Owner ControlServer's ``.workbench-control`` pipe."""

    def __init__(self, pipe):
        super().__init__()
        self.pipe = pipe + '.workbench-control'

    def request(self, operation, body):
        request_id = 'request-' + uuid4().hex
        request = {'protocol': WORKBENCH_PROTOCOL, 'request_id': request_id,
                   'operation': operation, 'body': body}
        with self.open_connection(self.pipe, timeout=2, validator=validate_workbench_wire) as connection:
            connection.send(request, timeout=2)
            response = connection.recv(timeout=8)
        if response['request_id'] != request_id:
            raise TraderError('E_SCOPE', 'The Workbench command response has a different request identity')
        if error := response.get('error'):
            raise TraderError(error['code'], error.get('message', 'The Runtime refused the Workbench command'))
        return response['result']


__all__ = [
    'WORKBENCH_ACTOR',
    'WORKBENCH_OPERATIONS',
    'WORKBENCH_PROTOCOL',
    'RuntimeWorkbenchClient',
    'validate_workbench_wire',
]
