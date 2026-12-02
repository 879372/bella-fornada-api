from datetime import datetime, time, timedelta

from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework.exceptions import ValidationError


def filter_period(queryset, params, field):
    dates = {}
    for key in ('data_inicio', 'data_fim'):
        value = params.get(key)
        if not value:
            continue
        try:
            dates[key] = parse_date(value)
        except ValueError:
            dates[key] = None
        if dates[key] is None:
            raise ValidationError({key: 'Informe uma data válida no formato AAAA-MM-DD.'})
    if dates.get('data_inicio') and dates.get('data_fim') and dates['data_inicio'] > dates['data_fim']:
        raise ValidationError({'data_fim': 'A data final deve ser igual ou posterior à inicial.'})
    for key, date in dates.items():
        # Intervalo fechado nas datas locais, incluindo todo o último dia.
        if key == 'data_fim':
            if date.year == 9999 and date.month == 12 and date.day == 31:
                queryset = queryset.filter(**{f'{field}__date__lte': date})
                continue
            date += timedelta(days=1)
        boundary = timezone.make_aware(datetime.combine(date, time.min))
        queryset = queryset.filter(**{f'{field}__gte' if key == 'data_inicio' else f'{field}__lt': boundary})
    return queryset

