# Fibre signal monitor
Reads the optical Rx power from a Huawei HG8546M ONT every 5 minutes and logs it to a CSV file.

Setup: install Python and Selenium (pip install selenium), put chromedriver.exe next to ont_monitor.py,
run it once to create ont_credentials.txt, put your router login in that file, then run:
python ont_monitor.py --loop 300
