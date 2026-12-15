#!/bin/bash
export LC_ALL=C
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

check_service() {
    local metric="$1"
    local service="$2"
    local status

    status=$(systemctl is-active "$service" 2>/dev/null)

    if [[ "$status" == "active" ]]; then
        echo "Statistic.${metric}: 0"
        echo "Message.${metric}: ${service} is active"
    else
        echo "Statistic.${metric}: 1"
        echo "Message.${metric}: ${service} is ${status:-unknown}"
    fi
}

check_service CUPS cups.service
check_service RingCentral ringcentral-fax-worker.service

if status=$(lpstat -h localhost -p sap_rfax_test 2>&1); then
    if [[ "$status" == *disabled* ]]; then
        echo "Statistic.FaxQueue: 1"
        echo "Message.FaxQueue: sap_rfax_test is disabled"
    elif [[ "$status" == *enabled* ]]; then
        echo "Statistic.FaxQueue: 0"
        echo "Message.FaxQueue: sap_rfax_test is enabled"
    else
        echo "Statistic.FaxQueue: 1"
        echo "Message.FaxQueue: Queue status could not be confirmed"
    fi
else
    echo "Statistic.FaxQueue: 1"
    echo "Message.FaxQueue: Unable to query sap_rfax_test"
fi

exit 0
