"""gRPC lab fixture with a cancellable unary call and a server stream."""

from concurrent import futures
from threading import Event

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from grpc_reflection.v1alpha import reflection

import lab_pb2
import lab_pb2_grpc


SERVICE_NAME = lab_pb2.DESCRIPTOR.services_by_name["LabService"].full_name


class LabService(lab_pb2_grpc.LabServiceServicer):
    def GetInfo(self, request, context):
        if request.reject:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "requested application rejection")
        return lab_pb2.InfoReply(service_name="grpc-lab")

    def Wait(self, request, context):
        if request.delay_ms > 30000:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "delay_ms must be at most 30000")
        reply = lab_pb2.WaitReply(delay_ms=request.delay_ms)
        remaining = context.time_remaining()
        # gRPC Core can represent an absent deadline as a very distant one.
        if remaining is not None and 0 <= remaining < 3600:
            reply.deadline_budget_ms = int(remaining * 1000)
        cancelled = Event()
        if context.add_callback(cancelled.set):
            cancelled.wait(request.delay_ms / 1000)
        return reply

    def Watch(self, request, context):
        if not 1 <= request.count <= 600 or request.interval_ms > 5000:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "need 1–600 events and interval_ms <= 5000")
        cancelled = Event()
        if not context.add_callback(cancelled.set):
            return
        interval = request.interval_ms / 1000
        for sequence in range(1, request.count + 1):
            if sequence > 1 and cancelled.wait(interval):
                return
            yield lab_pb2.Event(sequence=sequence)


def main():
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=8))
    lab_pb2_grpc.add_LabServiceServicer_to_server(LabService(), server)
    health_service = health.HealthServicer()
    health_service.set(SERVICE_NAME, health_pb2.HealthCheckResponse.SERVING)
    health_pb2_grpc.add_HealthServicer_to_server(health_service, server)
    reflection.enable_server_reflection((SERVICE_NAME, health.SERVICE_NAME, reflection.SERVICE_NAME), server)
    address = "0.0.0.0:50051"
    server.add_insecure_port(address)
    server.start()
    print(f"{SERVICE_NAME} listening on {address}", flush=True)
    server.wait_for_termination()


if __name__ == "__main__":
    main()
