from datetime import datetime
import os

import ffmpeg


async def violate_resolution(in_file, out_file, resolution_x, resolution_y):
    if os.path.exists(out_file):
        os.remove(out_file)
    input_stream = ffmpeg.input(in_file)
    output = ffmpeg.output(
        input_stream,
        out_file,
        vf=f"scale={resolution_x}:{resolution_y}",
    )
    ffmpeg.run(output)


flopped_users = {}


def is_flopped(message):
    return message.author.id in flopped_users


def flopper_engage(user):
    flopped_users[user.id] = True
    return user.name


def flopper_disengage(user):
    if user.id in flopped_users:
        del flopped_users[user.id]
    return user.name


# Populate birthdays with your own non-sensitive IDs if you want to enable greetings.
BIRTHDAYS = {
    # "user_id_here": (2, 25, 1995),
}


def birthday_greeting(user, age):
    return f"Happy birthday, {user.name}! You are {age} today."


def check_today_birthdays():
    today = datetime.now()
    todays_birthdays = []

    for user_id, (month, day, birth_year) in BIRTHDAYS.items():
        if today.month == month and today.day == day:
            age = today.year - birth_year
            todays_birthdays.append((user_id, age))

    return todays_birthdays
