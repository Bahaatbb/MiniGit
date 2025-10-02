# MiniGit

A minimal, Git-like version control system written in Python.  
It supports basic Git operations such as `init`, `add`, `commit`, `branch`, `checkout`, and even a lightweight `web` interface to visualize the repository.  

This project is designed for learning purposes — to explore how Git works under the hood.  


## Features
- Initialize a repository (`init`)  
- Stage files (`add`)  
- Commit changes with messages (`commit`)  
- Manage branches (`branch`, `checkout`)  
- Simple web UI (`web --port <port>`)  


## Installation
Clone the repository and navigate into it:

```bash
git clone https://github.com/yourusername/minigit.git
cd minigit
```

## Usage
### Initialize a repository

```bash
mkdir repos/project1
cd repos/project1
python3 ../../minigit.py init
```
### Add and commit files
```bash 
echo "hello" > hello.txt
python ../../minigit.py add .
python3 ../../minigit.py commit -m "Add hello.txt"
```

### Create and switch branches
```bash
python3 ../../minigit.py branch "feature-x"
python3 ../../minigit.py checkout "feature-x"
echo "Feature X stuff" > feature.txt
python ../../minigit.py add .
python3 ../../minigit.py commit -m "Add feature.txt"
```

### Start the web interface
```bash
cd repos/project1
python3 ../../minigit.py web --port 5000
```