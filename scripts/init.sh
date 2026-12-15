#!/bin/sh
set -e

echo "Running database migrations..."
python manage.py migrate --noinput

echo "Preparing database messaging..."
python manage.py setup_service_broker

# puts defaults in the Setting DB table
echo "Initializing default settings..."
python manage.py metrics_service init-default-settings

# Initialize ServiceID for django-ansible-base
echo "Initializing django-ansible-base ServiceID..."
python manage.py metrics_service init-service-id

# puts TASK_GROUPS in the Task DB table
echo "Initializing system tasks..."
python manage.py metrics_service init-system-tasks
