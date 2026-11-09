FROM graynet-host:0.1
RUN apk add --no-cache python3
COPY http_workload.py /opt/graynet/http_workload.py
COPY edge_traffic.py /opt/graynet/edge_traffic.py
COPY pool_workload.py /opt/graynet/pool_workload.py
COPY dns_workload.py /opt/graynet/dns_workload.py
